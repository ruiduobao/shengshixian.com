#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CTAmap 研究勘误/修订 → 独立审签核验 + 主线逐文件核对的本地静态审阅页生成器。

特性：
- 仅用 Python 标准库；--admission-pin <回执>=<外部固定SHA256>（可多份）与 --out-dir。
- 只读核对主线研究包（--mainline-git-dir + --mainline-ref，或 --mainline-tree）：
  原件 SHA-256 vs 外部固定值；独立性/结论/研究边界标记；审批路径与前缀包含；
  文件数（回执 files/approved_paths/approved_file_count 或等价字段 vs 主线实际）；
  逐文件字节与 SHA-256；对象绑定（issue/event/revision/root_key/fids/rows/field 等）；
  base_commit 存在/祖先/基线无旧文件（git 模式）。
- 字段不足明确列出（如缺 approved_file_count、缺结构化对象绑定字段、无内嵌签名块）；
  只用实证，绝不伪造签名/回执；不声称密码学验签。
- 输出不含敏感信息、绝对路径、内部审批人信息；noindex、无脚本、无外部资源（jiaoqu 仅两条真实公开 https 出处）；
  不写 Git/源件/云/GIS/生产；研究候选禁止正式公开。

用法：
  python -I -B -X utf8 verified_review_generator.py \
      --mainline-git-dir <主线git仓库> --mainline-ref master \
      --admission-pin <jiaoqu admission.json>=<外部固定SHA256> \
      --admission-pin <leshan admission.json>=<外部固定SHA256> \
      --out-dir <demo> [--json]
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import html
import io
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

TOOL_VERSION = "3.0.0-verified"
MAX_JSON_BYTES = 4 * 1024 * 1024
MAX_TEXT = 6000
MAX_LIST = 800

HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
EVENT_ID_RE = re.compile(r"^[A-Za-z0-9_]{3,64}$")
SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,160}$")
ISSUE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{2,180}$")
REV_KEY_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
CODE6_RE = re.compile(r"^[0-9]{6}$")
SOURCE_ID_RE = re.compile(r"^PUB-SRC-[0-9]{1,3}$")
CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
PLACEHOLDER_RE = re.compile(r"\{\{([A-Z0-9_]+)\}\}")

# 宿主机绝对路径 / 私有根挂载 / 作者目录 —— 渲染输出与回执绑定路径都禁止。
HOST_PATH_PATTERNS = (
    re.compile(r"(?i)(?<![A-Za-z0-9])[A-Za-z]:[\\/]"),
    re.compile(r"(?:^|[\s\"'=(:\[])/(?:d|e|f|z|c)/"),
    re.compile(r"(?i)@(?:work|geo_ctamap|mainline_repo|f_root|root_id)/"),
    re.compile(r"(?i)\bUsers\\Administrator\b"),
    re.compile(r"(?i)/Users/[A-Za-z0-9._-]+/"),
    re.compile(r"\\\\[A-Za-z0-9._-]+\\"),
)

PASS_WORDS = {"pass", "passed", "ok", "approved", "通过", "true"}
FAIL_WORDS = {"fail", "failed", "reject", "rejected", "not_passed", "未通过", "不通过", "false"}

# 独验仅限“研究包证据复核”；这些越权声明一旦为真即拒绝。
SCOPE_DENY_KEYS = (
    "apply_allowed", "publish_allowed", "formal_ingestion", "production",
    "production_admission", "admitted", "official_confirmation", "gazette_confirmed",
    "git_write", "cloud_write", "source_modified", "applied_to_source_or_production",
    "received_or_committed",
)

PIN_ROLE_ZH = {
    "source_gpkg_binding": "源 GPKG 绑定（既有，未重算）",
    "source_gpkg_manifest": "源 GPKG 清单",
    "before_rows_pin_set": "修订前行钉集合",
    "repair_isolation_summary": "既有修复隔离摘要",
    "repair_isolation_rows": "既有修复隔离行数据",
    "repair_eight_geometry_evidence": "既有八行几何证据",
    "repair_unresolved_items": "既有未决事项",
    "repair_receipt": "既有修复回执",
    "independent_audit_receipt": "前序独立审计（旧任务，非本返工包独验）",
    "hefei_targets_screenshot": "既有截图定位",
    "derived_locator_contact_sheet": "派生定位总表",
    "local_chronology_1949_1979": "本地年表",
    "historical_roster_1961": "历史名录",
    "atlas_1961_county_index": "图册索引",
    "mainline_1961_year_page": "主干年度页",
    "mainline_model_manifest": "年度差异模型清单",
    "mainline_sop_readme": "修订 SOP 说明",
    "mainline_sop_revision_schema": "修订 SOP 模式",
    "chronology": "本地年表正文",
    "chronology_index": "dots 原始事件索引",
    "annual_roster": "年度原名录（无 QA 标注列）",
    "annual_roster_with_qa_flags": "增强名录（含 QA 标注，_qa_pin_id 来源）",
    "issue_ledger": "问题台账",
    "ledger_source_pins": "台账源钉",
}

REHASH_ZH = {
    "REPORTED_EXISTING_BINDING_NOT_REHASHED_NOT_OPENED_FOR_HASH": "既有绑定，未重算、未打开哈希",
    "REHASHED_SMALL_LOCAL_READONLY": "小文件只读重算",
    "REHASHED_LEAF_READONLY": "叶文件只读重算",
    "REHASHED_VIA_GIT_READ_ONLY": "经 Git 只读重算",
}

REVIEW_REASON_ZH = {
    "RESEARCH_ONLY_NOT_APPLIED": "仅研究候选，未应用",
    "REMARK_FIELD_REQUIRES_HUMAN_REVIEW": "备注字段需人工审阅",
    "FIELD_NOT_IN_AUTO_APPLY_ALLOWLIST": "字段不在自动应用白名单",
    "SUPPLEMENTARY_LOCAL_SOURCE_PENDING": "待补充属地本地史料",
}


class GenError(Exception):
    """生成器基础错误。"""


class InputError(GenError):
    """输入缺失/格式错误。"""


class UnsafeError(GenError):
    """不安全内容或越权声明。"""


class IntegrityError(GenError):
    """摘要/绑定/一致性校验失败。"""


class OutputPathError(GenError):
    """输出路径受保护。"""


def sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def has_host_path(text: str) -> bool:
    return any(p.search(text or "") for p in HOST_PATH_PATTERNS)


def reject_host_path(text: str, label: str) -> str:
    if has_host_path(text):
        raise UnsafeError("字段 %s 含宿主机绝对路径/根挂载/作者目录，已拒绝" % label)
    return text


def s(value: Any, label: str, max_len: int = MAX_TEXT, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise InputError("字段 %s 必须是字符串" % label)
    t = value.strip()
    if not t and not allow_empty:
        raise InputError("字段 %s 不能为空" % label)
    if len(t) > max_len:
        raise UnsafeError("字段 %s 超长（>%d）" % (label, max_len))
    if CONTROL_RE.search(t):
        raise UnsafeError("字段 %s 含控制字符" % label)
    return reject_host_path(t, label)


def opt_s(value: Any, label: str, max_len: int = MAX_TEXT) -> str:
    if value is None:
        return ""
    return s(value, label, max_len=max_len, allow_empty=True)


def as_int(value: Any, label: str, lo: int | None = None, hi: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise InputError("字段 %s 必须是整数" % label)
    if lo is not None and value < lo:
        raise InputError("字段 %s 小于下限" % label)
    if hi is not None and value > hi:
        raise InputError("字段 %s 超过上限" % label)
    return value


def opt_int(value: Any, lo: int = 0, hi: int = 10**9) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < lo or value > hi:
        return None
    return value


def hex64(value: Any, label: str) -> str:
    t = s(value, label, 64)
    if not HEX64_RE.fullmatch(t):
        raise UnsafeError("字段 %s 不是合法 SHA-256" % label)
    return t


def identifier(value: Any, pattern: re.Pattern[str], label: str) -> str:
    t = s(value, label, 200)
    if not pattern.fullmatch(t):
        raise UnsafeError("字段 %s 不符合标识符白名单" % label)
    if ".." in t:
        raise UnsafeError("字段 %s 含连续点号" % label)
    return t


def enum_code(value: Any, label: str) -> str:
    t = s(value, label, 80)
    if not re.fullmatch(r"[A-Z][A-Z0-9_]{1,79}", t):
        raise InputError("字段 %s 枚举格式非法" % label)
    return t


def https_url(value: Any, label: str) -> tuple[str, str]:
    t = s(value, label, 500)
    if any(c in t for c in ' "\'<>`\\') or CONTROL_RE.search(t):
        raise UnsafeError("字段 %s URL 含非法字符" % label)
    try:
        parts = urlsplit(t)
        _ = parts.port
    except ValueError as exc:
        raise UnsafeError("字段 %s URL 非法" % label) from exc
    if parts.scheme.lower() != "https":
        raise UnsafeError("字段 %s 仅允许 https 公开链接" % label)
    if parts.username or parts.password or parts.port is not None:
        raise UnsafeError("字段 %s 不允许 URL 凭据/端口" % label)
    host = (parts.hostname or "").lower()
    if not host or "." not in host or host in ("localhost",) or host.endswith(".local"):
        raise UnsafeError("字段 %s 不是公开域名" % label)
    if host.replace(".", "").isdigit() or ":" in host:
        raise UnsafeError("字段 %s 不允许 IP" % label)
    if not parts.path or parts.path == "/":
        raise UnsafeError("字段 %s 缺少页面路径" % label)
    return t, host


def as_obj(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise InputError("%s 必须是 JSON 对象" % label)
    return value


def as_list(value: Any, label: str) -> list[Any]:
    if not isinstance(value, list):
        raise InputError("%s 必须是 JSON 数组" % label)
    if len(value) > MAX_LIST:
        raise UnsafeError("%s 元素过多" % label)
    return value


def read_json(path: Path, label: str) -> tuple[Any, bytes]:
    if not path.is_file():
        raise InputError("缺少输入文件：%s" % label)
    raw = path.read_bytes()
    if len(raw) > MAX_JSON_BYTES:
        raise UnsafeError("输入文件过大：%s" % label)
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except UnicodeDecodeError as exc:
        raise InputError("输入不是 UTF-8：%s" % label) from exc
    except json.JSONDecodeError as exc:
        raise InputError("输入不是合法 JSON：%s" % label) from exc
    return data, raw


def within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def validate_out_dir(out_dir: Path, input_dirs: list[Path]) -> Path:
    out = Path(out_dir).expanduser().resolve()
    parts = {p.lower() for p in out.parts}
    if "public" in parts or ".git" in parts:
        raise OutputPathError("输出目录不得位于 public/ 或 .git/ 内")
    if out == out.parent or out == Path(out.anchor):
        raise OutputPathError("输出目录不能是磁盘根")
    for inp in input_dirs:
        inp = inp.expanduser().resolve()
        if out == inp or within(out, inp) or within(inp, out):
            raise OutputPathError("输出目录不得与输入包相同或互相包含：%s" % inp.name)
    if out.exists() and not out.is_dir():
        raise OutputPathError("输出路径已存在且不是目录")
    return out


def assert_research_flags(obj: dict[str, Any], label: str) -> None:
    if obj.get("research_only") is not True:
        raise UnsafeError("%s 必须声明 research_only=true" % label)
    for key in ("apply_allowed", "publish_allowed", "formal_ingestion"):
        if key in obj and obj.get(key) is not False:
            raise UnsafeError("%s.%s 必须为 false（研究候选禁止应用/发布/正式收录）" % (label, key))


def assert_no_mutation(obj: dict[str, Any], label: str) -> None:
    for key in ("applied_to_source_or_production", "source_modified", "geometry_changed",
                "division_codes_changed", "source_db_modified", "cloud_touched", "dispatched",
                "original_remark_deleted", "git_write", "production_write"):
        if key in obj and obj.get(key) is not False:
            raise UnsafeError("%s.%s 必须为 false" % (label, key))


# ---------------------------------------------------------------------------
# 独立回执核验：真实文件绑定 + 身份标记 + 研究证据范围
# ---------------------------------------------------------------------------

def _binding_get(data: dict[str, Any], *keys: str) -> Any:
    for container in (data, data.get("package"), data.get("scope"), data.get("binding"), data.get("identity")):
        if isinstance(container, dict):
            for k in keys:
                if container.get(k) not in (None, ""):
                    return container[k]
    return None


def _norm_verdict(value: Any) -> str | None:
    if isinstance(value, bool):
        return "passed" if value else "failed"
    if isinstance(value, str):
        v = value.strip().lower()
        if v in PASS_WORDS:
            return "passed"
        if v in FAIL_WORDS:
            return "failed"
    if isinstance(value, dict):
        for k in ("independent_verification_passed", "passed", "ok", "verdict", "status", "result"):
            if k in value:
                r = _norm_verdict(value[k])
                if r:
                    return r
    return None


def _verify_receipt_files(data: dict[str, Any], input_dir: Path) -> tuple[bool, str, list[dict[str, str]]]:
    """核验回执绑定的真实文件 sha。返回 (ok, code, checked)。"""
    checked: list[dict[str, str]] = []
    bound = data.get("bound_files")
    sums_sha = _binding_get(data, "sha256sums_sha256", "sha256sums_sha", "sums_sha256")

    # 1) bound_files: {包内相对路径: 声称 sha256}，逐文件读盘重算。
    if isinstance(bound, dict) and bound:
        any_ok = False
        for rel, claimed in bound.items():
            if not isinstance(rel, str) or not isinstance(claimed, str):
                return False, "BOUND_FILES_FORMAT", checked
            if ".." in rel.replace("\\", "/").split("/") or rel.startswith("/") or re.match(r"(?i)^[a-z]:", rel):
                return False, "BOUND_PATH_UNSAFE", checked
            fp = (input_dir / rel).resolve()
            if not within(fp, input_dir.resolve()) or not fp.is_file():
                return False, "BOUND_FILE_MISSING:" + rel, checked
            actual = sha256_bytes(fp.read_bytes())
            checked.append({"path": rel, "claimed": claimed.lower(), "actual": actual})
            if not HEX64_RE.fullmatch(claimed.strip().lower()):
                return False, "BOUND_SHA_FORMAT:" + rel, checked
            if actual != claimed.strip().lower():
                return False, "SHA_MISMATCH:" + rel, checked
            any_ok = True
        if any_ok:
            return True, "BOUND_FILES_VERIFIED", checked

    # 2) sha256sums_sha256：回执声称的 SHA256SUMS(.txt) 文件整体摘要，读盘重算比对。
    if isinstance(sums_sha, str) and sums_sha:
        target = None
        for name in ("SHA256SUMS.txt", "SHA256SUMS"):
            cand = input_dir / name
            if cand.is_file():
                target = cand
                break
        if target is None:
            return False, "SHA256SUMS_NOT_FOUND", checked
        actual = sha256_bytes(target.read_bytes())
        checked.append({"path": target.name, "claimed": sums_sha.lower(), "actual": actual})
        if actual != sums_sha.strip().lower():
            return False, "SHA256SUMS_SHA_MISMATCH", checked
        return True, "SHA256SUMS_VERIFIED", checked

    return False, "NO_VERIFIABLE_FILE_BINDING", checked


def verify_independent_receipt(receipt_path: Path, model: dict[str, Any], input_dir: Path) -> dict[str, Any]:
    """返回 {state: passed|invalid, ...}。任何不满足都不给 passed。"""
    path = Path(receipt_path).expanduser()
    if not path.is_file():
        raise InputError("独立回执文件不存在：%s" % path.name)
    raw = path.read_bytes()
    if len(raw) > 1024 * 1024:
        raise UnsafeError("独立回执过大")
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InputError("独立回执不是合法 UTF-8 JSON") from exc
    data = as_obj(data, "独立回执")

    problems: list[str] = []
    signer_raw = _binding_get(data, "signer", "signed_by", "reviewer", "auditor", "independent_reviewer")
    if not signer_raw or not isinstance(signer_raw, str):
        problems.append("MISSING_SIGNER")
        signer = "未记录"
    else:
        signer = signer_raw.strip()[:120]

    signed_at = opt_s(_binding_get(data, "signed_at", "signed_at_utc", "date", "timestamp", "audit_finished_utc"),
                      "signed_at", 64) or "未记录"
    verdict = _norm_verdict(data.get("verdict", data.get("status", data.get("result"))))
    if verdict is None:
        problems.append("BAD_VERDICT")
    if verdict == "failed":
        return {"state": "failed", "reason": "RECEIPT_FAILED", "detail": "署名独立回执结论为未通过。",
                "signer": signer, "signed_at": signed_at, "receipt_sha256": sha256_bytes(raw)}

    # 身份标记核验。
    kind = model["kind"]
    if kind == "jiaoqu":
        want = {"issue_id": model.get("issue_id"), "event_id": model.get("event_id"),
                "revision_root": model.get("revision_root")}
        for key, want_val in want.items():
            got = _binding_get(data, key)
            if got in (None, ""):
                problems.append("MISSING_IDENTITY:" + key)
            elif str(got) != str(want_val):
                problems.append("IDENTITY_MISMATCH:" + key)
        rrk = _binding_get(data, "revision_root_key")
        if rrk and model.get("revision_root_key") and rrk != model["revision_root_key"]:
            problems.append("IDENTITY_MISMATCH:revision_root_key")
    else:  # leshan
        want_pkg = model.get("package_id")
        want_ev = model.get("event_id")
        got_pkg = _binding_get(data, "package_id", "revision_root", "issue_id")
        got_ev = _binding_get(data, "event_id")
        if want_pkg and (got_pkg in (None, "")):
            problems.append("MISSING_IDENTITY:package_id")
        elif want_pkg and got_pkg and str(got_pkg) != str(want_pkg):
            # 允许回执用 event_id 作主绑定，但 package/event 至少一组要匹配。
            if not (got_ev and want_ev and str(got_ev) == str(want_ev)):
                problems.append("IDENTITY_MISMATCH:package_id")
        if want_ev:
            if got_ev in (None, ""):
                # event 可由 package 绑定覆盖；若 package 已匹配则不强制。
                if not (got_pkg and want_pkg and str(got_pkg) == str(want_pkg)):
                    problems.append("MISSING_IDENTITY:event_id")
            elif str(got_ev) != str(want_ev):
                problems.append("IDENTITY_MISMATCH:event_id")

    # 真实文件绑定 + 真实 sha（读盘重算，不信声称值）。
    files_ok, file_code, checked = _verify_receipt_files(data, input_dir)
    if not files_ok:
        problems.append(file_code)

    # 范围：独验仅限研究包证据，拒绝越权的应用/发布/正式/生产声明。
    scope = data.get("scope")
    scope_text = json.dumps(scope, ensure_ascii=False) if scope is not None else ""
    if isinstance(scope, str) and scope and "research" not in scope.lower() and "研究" not in scope:
        problems.append("SCOPE_NOT_RESEARCH_EVIDENCE")
    for key in SCOPE_DENY_KEYS:
        if key in data and data.get(key) is True:
            problems.append("SCOPE_DENIED:" + key)
    if isinstance(scope, dict):
        for key in SCOPE_DENY_KEYS:
            if scope.get(key) is True:
                problems.append("SCOPE_DENIED:" + key)
    # 明确的越权措辞。
    blob = json.dumps(data, ensure_ascii=False)
    for bad_phrase in ("正式发布", "已准入生产", "同意上线", "法定行政区划", "官方确认代码"):
        if bad_phrase in blob:
            problems.append("SCOPE_CLAIM:" + bad_phrase)

    summary = opt_s(data.get("summary", data.get("note", data.get("conclusion"))), "summary", 500)

    if problems:
        # 核验不通过：绝不显示为通过；给出真实原因（如旧包 sha 不符/缺身份）。
        reason = problems[0].split(":", 1)[0]
        return {
            "state": "invalid", "reason": reason, "problems": problems,
            "detail": "独立回执核验未通过：" + "；".join(problems[:6]),
            "signer": signer, "signed_at": signed_at, "summary": summary,
            "receipt_sha256": sha256_bytes(raw), "checked_files": checked,
        }

    return {
        "state": "passed", "reason": "RESEARCH_EVIDENCE_INDEPENDENTLY_VERIFIED",
        "detail": "署名独立回执核验通过：身份标记一致、绑定文件 SHA-256 已读盘重算一致；独验仅限研究包证据，不代表应用/发布/正式准入。",
        "signer": signer, "signed_at": signed_at, "summary": summary,
        "receipt_sha256": sha256_bytes(raw), "checked_files": checked,
        "scope_note": "仅研究包证据独验；未授权应用、发布、正式收录或生产变更。",
    }


# ---------------------------------------------------------------------------
# 包完整性（SHA256SUMS / manifest），可选；真实包存在即强校验
# ---------------------------------------------------------------------------

def verify_package_integrity(input_dir: Path, loaded: dict[str, tuple[Any, bytes]]) -> tuple[str, list[dict[str, Any]]]:
    hashes: list[dict[str, Any]] = []
    for name, (_obj, raw) in loaded.items():
        hashes.append({"name": name, "bytes": len(raw), "sha256": sha256_bytes(raw)})

    sums_path = None
    for name in ("SHA256SUMS.txt", "SHA256SUMS"):
        if (input_dir / name).is_file():
            sums_path = input_dir / name
            break
    if sums_path is None:
        return "no-checksum-manifest", hashes

    text = sums_path.read_text(encoding="utf-8-sig")
    sums: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        parts = line.strip().split("  ", 1)
        if len(parts) != 2 or not HEX64_RE.fullmatch(parts[0]):
            raise IntegrityError("SHA256SUMS 格式非法")
        name = parts[1]
        if "\\" in name or name.startswith("/") or any(seg in ("", ".", "..") for seg in name.split("/")):
            raise IntegrityError("SHA256SUMS 文件名非法")
        sums[name] = parts[0]

    # 校验所有被加载且在 sums 中的文件；sums 列出的文件若在盘上也校验。
    checked_any = False
    for name, want in sums.items():
        fp = input_dir / name
        if not fp.is_file():
            # 清单可能含未加载的大文件；缺失不致命（轻量包），但记录。
            continue
        actual = sha256_bytes(fp.read_bytes())
        if actual != want:
            raise IntegrityError("文件与 SHA256SUMS 不一致：%s" % name)
        checked_any = True
    for item in hashes:
        if item["name"] in sums and item["sha256"] != sums[item["name"]]:
            raise IntegrityError("加载文件摘要与清单不一致：%s" % item["name"])

    # manifest.json files 段（仅 jiaoqu 小写 manifest.json；Windows 大小写不敏感需显式判名）。
    exact_lower = any(p.name == "manifest.json" for p in input_dir.iterdir())
    manifest_path = input_dir / "manifest.json"
    if exact_lower and manifest_path.is_file():
        man, mraw = read_json(manifest_path, "manifest.json")
        if isinstance(man, dict) and isinstance(man.get("files"), dict):
            for name, ent in man["files"].items():
                if isinstance(ent, dict) and name in loaded and ent.get("sha256"):
                    raw = loaded[name][1]
                    if sha256_bytes(raw) != ent["sha256"] or (isinstance(ent.get("bytes"), int) and len(raw) != ent["bytes"]):
                        raise IntegrityError("manifest.files 摘要/字节不一致：%s" % name)
        hashes.append({"name": "manifest.json", "bytes": len(mraw), "sha256": sha256_bytes(mraw)})

    return ("verified" if checked_any else "sums-present"), hashes


# ---------------------------------------------------------------------------
# Jiaoqu 引用返工包（public-summary.json + issue.json + deltas/...）
# ---------------------------------------------------------------------------

def _parse_public_source(item: Any, label: str, default_year: int | None = None) -> dict[str, Any]:
    o = as_obj(item, label)
    sid = identifier(o.get("id"), SOURCE_ID_RE, label + ".id")
    title = s(o.get("title"), label + ".title", 240)
    publisher = opt_s(o.get("publisher"), label + ".publisher", 200)
    url, host = https_url(o.get("url"), label + ".url")
    chapter = s(o.get("chapter_or_locator"), label + ".chapter_or_locator", 600)
    quote = s(o.get("quote"), label + ".quote", 800)
    year = as_int(o.get("event_year", default_year), label + ".event_year", 1800, 2200)
    return {
        "id": sid, "title": title, "publisher": publisher, "url": url, "host": host,
        "chapter": chapter, "quote": quote, "year": year,
        "page_date": opt_s(o.get("page_date"), label + ".page_date", 64),
        "access_note": opt_s(o.get("access_note"), label + ".access_note", 300),
        "quote_exact_note": opt_s(o.get("quote_exact_note"), label + ".quote_exact_note", 400),
        "text_variant_note": opt_s(o.get("text_variant_note"), label + ".text_variant_note", 600),
    }


def _parse_locator(loc: Any, label: str) -> dict[str, Any]:
    o = as_obj(loc, label)
    layer = s(o.get("atlas_layer"), label + ".atlas_layer", 64)
    if not re.fullmatch(r"[A-Za-z0-9_]{2,40}", layer):
        raise UnsafeError("%s.atlas_layer 非法" % label)
    page = as_int(o.get("atlas_page_no"), label + ".page", 1, 9999)
    page_file = s(o.get("atlas_page_file"), label + ".page_file", 64)
    if not re.fullmatch(r"pages/page-[0-9]{4}\.png", page_file) or page_file != "pages/page-%04d.png" % page:
        raise UnsafeError("%s.page_file 与页号不匹配" % label)
    cell = s(o.get("atlas_cell_id"), label + ".cell", 32)
    if not re.fullmatch(r"r[0-9]{1,3}c[0-9]{1,3}", cell):
        raise UnsafeError("%s.cell 非法" % label)
    rect_raw = as_list(o.get("atlas_cell_rect_px"), label + ".rect")
    if len(rect_raw) != 4:
        raise InputError("%s.rect 需 4 整数" % label)
    rect = [as_int(x, label + ".rect", 0, 100000) for x in rect_raw]
    size_raw = as_list(o.get("atlas_page_size_px"), label + ".size")
    if len(size_raw) != 2:
        raise InputError("%s.size 需 2 整数" % label)
    w, h = as_int(size_raw[0], label + ".w", 1, 100000), as_int(size_raw[1], label + ".h", 1, 100000)
    if not (rect[0] < rect[2] <= w and rect[1] < rect[3] <= h):
        raise IntegrityError("%s.rect 超出页面" % label)
    return {
        "layer": layer, "page": page, "page_file": page_file, "cell": cell,
        "row": as_int(o.get("atlas_row"), label + ".row", 0, 1000),
        "col": as_int(o.get("atlas_col"), label + ".col", 0, 1000),
        "rect": rect, "w": w, "h": h,
        "page_sha": hex64(o.get("atlas_page_sha256"), label + ".page_sha"),
        "pixel_sha": hex64(o.get("atlas_page_pixel_sha256"), label + ".pixel_sha"),
    }


def _parse_jiaoqu_issue_row(item: Any, label: str) -> dict[str, Any]:
    o = as_obj(item, label)
    fid = as_int(o.get("fid"), label + ".fid", 1, 10**9)
    code = s(o.get("code"), label + ".code", 6)
    if not CODE6_RE.fullmatch(code):
        raise UnsafeError("%s.code 非 6 位" % label)
    before = s(o.get("original_remark"), label + ".before", 1000)
    after = s(o.get("proposed_derived_remark"), label + ".after", 1000)
    if before == after:
        raise IntegrityError("%s 前后备注相同" % label)
    hist = s(o.get("isolated_history_ref"), label + ".hist_ref", 200)
    if not re.fullmatch(r"[A-Za-z0-9._:/#-]{1,200}", hist):
        raise UnsafeError("%s.hist_ref 非法" % label)
    return {
        "fid": fid, "code": code, "name": s(o.get("name"), label + ".name", 64),
        "prefecture": s(o.get("prefecture"), label + ".prefecture", 64),
        "province": s(o.get("province"), label + ".province", 64),
        "before": before, "after": after, "hist_ref": hist,
        "locator": _parse_locator(o.get("screenshot_locator"), label + ".locator"),
    }


def _parse_jiaoqu_pins(pins_obj: Any) -> list[dict[str, Any]]:
    if not isinstance(pins_obj, dict):
        return []
    out: list[dict[str, Any]] = []
    pins = pins_obj.get("pins")
    if not isinstance(pins, dict):
        return out
    for pid, val in pins.items():
        if not isinstance(pid, str) or not re.fullmatch(r"SP_[A-Z0-9_]{2,80}", pid):
            raise UnsafeError("源钉 ID 非法")
        v = as_obj(val, "pin." + pid)
        role = opt_s(v.get("role"), "pin.role", 80)
        rehash = opt_s(v.get("rehash_status"), "pin.rehash", 120)
        out.append({
            "id": pid,
            "role_zh": PIN_ROLE_ZH.get(role, "候选包源钉"),
            "sha256": hex64(v.get("sha256"), "pin.sha256"),
            "bytes": opt_int(v.get("bytes"), 0, 10**12) or 0,
            "rehash_zh": REHASH_ZH.get(rehash, "见候选包记录" if rehash else "未记录"),
        })
    return out


def _parse_jiaoqu_replay(replay_obj: Any) -> dict[str, Any] | None:
    if replay_obj is None:
        return None
    o = as_obj(replay_obj, "replay-results")
    assert_research_flags(o, "replay-results")
    fwd = as_obj(o.get("forward"), "replay.forward")
    rev = as_obj(o.get("reverse"), "replay.reverse")
    dig = as_obj(o.get("digests"), "replay.digests")

    def hx(mapping: dict[str, Any], key: str) -> str | None:
        v = mapping.get(key)
        return hex64(v, "replay." + key) if isinstance(v, str) and v else None

    pre = hx(dig, "preimage_target_rows")
    post = hx(dig, "postimage_target_rows")
    restored = hx(dig, "restored_target_rows")
    witness = hx(dig, "non_target_witness_rows")
    return {
        "forward_ok": fwd.get("ok") is True, "reverse_ok": rev.get("ok") is True,
        "restored_exact": rev.get("restored_equals_preimage_exactly") is True,
        "witness_unchanged": (fwd.get("non_target_witness_rows_unchanged") is True
                              and rev.get("non_target_witness_rows_unchanged") is True),
        "forward_matches_post": fwd.get("output_matches_declared_postimage_full") is True,
        "pre": pre, "post": post, "restored": restored, "witness": witness,
        "restored_matches_pre": bool(pre and restored and pre == restored),
        "source_modified": o.get("source_modified") is True,
    }


def _parse_jiaoqu_self_receipt(vr_obj: Any) -> dict[str, Any] | None:
    """候选包自检回执：明确不是独验。"""
    if vr_obj is None:
        return None
    o = as_obj(vr_obj, "verification-receipt")
    ex = as_obj(o.get("executed"), "vr.executed")
    verify = as_obj(ex.get("verify"), "vr.verify")
    plan = as_obj(ex.get("plan"), "vr.plan")
    summary = as_obj(plan.get("summary"), "vr.plan.summary")
    unit = as_obj(ex.get("unit_tests"), "vr.unit")
    replay = as_obj(ex.get("temp_derived_copy_replay"), "vr.replay")
    fail = as_obj(ex.get("failure_counterexamples"), "vr.failures")
    disclosure = o.get("self_check_disclosure")
    self_check_only = isinstance(disclosure, dict) and disclosure.get("self_check_only") is True
    return {
        "self_check_only": self_check_only,
        "self_signed": o.get("self_signed") is True,
        "independent_admission_requested": isinstance(disclosure, dict)
        and disclosure.get("independent_admission_requested") is True,
        "verify_ok": verify.get("ok") is True,
        "checks_total": opt_int(verify.get("checks_total")),
        "checks_failed": opt_int(verify.get("checks_failed")),
        "review_held": opt_int(summary.get("review_held_row_count")),
        "auto_apply": opt_int(summary.get("auto_apply_row_count")),
        "tests_ran": opt_int(unit.get("ran_tests")),
        "tests_result": opt_s(unit.get("result"), "unit.result", 20),
        "replay_forward_ok": replay.get("forward_ok") is True,
        "replay_reverse_ok": replay.get("reverse_ok") is True,
        "restored_exact": replay.get("restored_equals_preimage_exactly") is True,
        "failure_total": opt_int(fail.get("cases_total")),
        "failure_rejected": opt_int(fail.get("cases_rejected")),
        "note": opt_s(disclosure.get("note") if isinstance(disclosure, dict) else None, "disclosure.note", 500),
    }


def load_jiaoqu(input_dir: Path, loaded: dict[str, tuple[Any, bytes]], integrity: str,
                input_hashes: list[dict[str, Any]]) -> dict[str, Any]:
    ps = as_obj(loaded["public-summary.json"][0], "public-summary")
    iss = as_obj(loaded["issue.json"][0], "issue")
    assert_research_flags(ps, "public-summary")
    assert_no_mutation(ps, "public-summary")
    b = iss.get("boundaries")
    if isinstance(b, dict):
        assert_research_flags(b, "issue.boundaries")
        assert_no_mutation(b, "issue.boundaries")

    event_id = identifier(ps.get("event_id"), EVENT_ID_RE, "event_id")
    revision_root = identifier(ps.get("revision_root"), SLUG_RE, "revision_root")
    issue_id = identifier(ps.get("issue_id"), ISSUE_ID_RE, "issue_id")
    revision_root_key = identifier(ps.get("revision_root_key", iss.get("revision_root_key")), REV_KEY_RE, "revision_root_key")
    if iss.get("issue_id") != issue_id or iss.get("event_id") != event_id or iss.get("revision_root") != revision_root:
        raise IntegrityError("public-summary 与 issue 身份不一致")

    event_year = as_int(ps.get("event_year"), "event_year", 1800, 2200)
    event_obj = as_obj(iss.get("event"), "issue.event")
    event = {
        "event_id": event_id, "year": event_year,
        "type": opt_s(event_obj.get("event_type"), "event.type", 64),
        "level": opt_s(event_obj.get("level"), "event.level", 64),
        "target": opt_s(event_obj.get("target_name"), "event.target", 64),
        "description": s(event_obj.get("description"), "event.description", 500),
        "kind": opt_s(iss.get("event_kind"), "event_kind", 120),
    }

    sources = [_parse_public_source(x, "public_sources[%d]" % i, event_year)
               for i, x in enumerate(as_list(iss.get("public_sources"), "issue.public_sources"))]
    if not sources:
        sources = [_parse_public_source(x, "summary.sources[%d]" % i, event_year)
                   for i, x in enumerate(as_list(ps.get("event_title_evidence"), "event_title_evidence"))]
    if not sources:
        raise InputError("缺少公开出处")
    # 逐字引用策略：PUB-SRC-1 必须无句号、黄浦；PUB-SRC-2 黄埔区。仅校验真实包，不静默改写。
    by_id = {x["id"]: x for x in sources}
    s1 = by_id.get("PUB-SRC-1")
    if s1 is not None:
        if s1["quote"].endswith("。") or s1["quote"].endswith("."):
            raise IntegrityError("PUB-SRC-1 必须逐字无句号（引用返工要求）")
        if "黄浦" not in s1["quote"]:
            raise IntegrityError("PUB-SRC-1 逐字原文应作“黄浦”（无土旁），不得改写为黄埔")
    s2 = by_id.get("PUB-SRC-2")
    if s2 is not None and "黄埔区" not in s2["quote"]:
        raise IntegrityError("PUB-SRC-2 应保留“黄埔区”异文")

    scope = as_obj(iss.get("scope"), "issue.scope")
    table = s(scope.get("table"), "scope.table", 64)
    field_name = s(scope.get("field"), "scope.field", 32)
    target_count = as_int(scope.get("target_count"), "scope.target_count", 1, 500)
    rows = [_parse_jiaoqu_issue_row(x, "issue.rows[%d]" % i)
            for i, x in enumerate(as_list(iss.get("rows"), "issue.rows"))]
    rows.sort(key=lambda r: r["fid"])
    if len(rows) != target_count:
        raise IntegrityError("issue.rows 数量与 target_count 不一致")
    fids_scope = as_list(scope.get("fids"), "scope.fids")
    if sorted(r["fid"] for r in rows) != sorted(as_int(x, "scope.fid", 1, 10**9) for x in fids_scope):
        raise IntegrityError("issue.rows fid 集合与 scope.fids 不一致")

    # deltas 交叉校验（若提供）。
    delta_infos: dict[int, dict[str, Any]] = {}
    if "deltas.json" in loaded:
        deltas = as_obj(loaded["deltas.json"][0], "deltas")
        assert_research_flags(deltas, "deltas")
        for key, val in (("issue_id", issue_id), ("revision_root", revision_root), ("event_id", event_id)):
            if key in deltas and deltas.get(key) != val:
                raise IntegrityError("deltas.%s 身份不一致" % key)
        drows = as_list(deltas.get("rows"), "deltas.rows")
        if len(drows) != len(rows):
            raise IntegrityError("deltas.rows 数量不一致")
        by_fid = {r["fid"]: r for r in rows}
        for i, item in enumerate(drows):
            d = as_obj(item, "deltas.row[%d]" % i)
            fid = as_int(d.get("fid"), "deltas.fid", 1, 10**9)
            if fid not in by_fid:
                raise IntegrityError("deltas 含未知 fid=%d" % fid)
            pre = as_obj(d.get("preimage_full"), "deltas.pre")
            post = as_obj(d.get("postimage_full"), "deltas.post")
            if pre.get("备注") != by_fid[fid]["before"] or post.get("备注") != by_fid[fid]["after"]:
                raise IntegrityError("deltas 前后备注与 issue 不一致 fid=%d" % fid)
            if d.get("status") != "research_candidate_not_applied" or d.get("verified_applied") is not False:
                raise UnsafeError("deltas 行状态必须为未应用研究候选")
            if d.get("changed_columns") != ["备注"]:
                raise UnsafeError("deltas changed_columns 仅允许 [备注]")
            hist = as_obj(d.get("isolated_history"), "deltas.isolated_history")
            if hist.get("deleted") is not False or hist.get("original_value") != by_fid[fid]["before"]:
                raise UnsafeError("隔离历史未完整保留原备注 fid=%d" % fid)
            rb = as_obj(d.get("rollback"), "deltas.rollback")
            rev_edits = as_list(rb.get("reverse_field_edits"), "rollback.edits")
            if not any(as_obj(e, "e").get("column") == "备注"
                       and as_obj(e, "e").get("old") == by_fid[fid]["after"]
                       and as_obj(e, "e").get("new") == by_fid[fid]["before"] for e in rev_edits):
                raise IntegrityError("回滚反向编辑缺失或不一致 fid=%d" % fid)
            delta_infos[fid] = {
                "delta_id": opt_s(d.get("delta_id"), "delta_id", 160),
                "pre_digest": opt_s(d.get("preimage_digest_sha256"), "pre_digest", 64),
                "post_digest": opt_s(d.get("postimage_digest_sha256"), "post_digest", 64),
                "history_ns": opt_s(hist.get("history_namespace"), "history_ns", 200),
                "preserved": ["前像备注", "隔离历史原文", "回滚反向编辑新值", "deltas 旧值"],
                "review_reasons": [REVIEW_REASON_ZH.get(enum_code(x, "reason"), str(x))
                                    for x in as_list(d.get("review_reasons", []), "review_reasons")],
            }

    replay = _parse_jiaoqu_replay(loaded["replay-results.json"][0]) if "replay-results.json" in loaded else None
    pins = _parse_jiaoqu_pins(loaded["source-pins.json"][0]) if "source-pins.json" in loaded else []
    self_receipt = _parse_jiaoqu_self_receipt(loaded["verification-receipt.json"][0]) if "verification-receipt.json" in loaded else None

    ps_sources = ps.get("event_title_evidence")
    local_evidence: list[dict[str, Any]] = []
    if isinstance(ps_sources, list):
        pass
    le = ps.get("local_evidence_titles")
    if isinstance(le, list):
        for i, item in enumerate(le):
            o = as_obj(item, "local_evidence[%d]" % i)
            local_evidence.append({
                "title": s(o.get("title"), "le.title", 200),
                "locator": s(o.get("locator"), "le.locator", 400),
                "quote": opt_s(o.get("quote"), "le.quote", 400),
                "event_id": opt_s(o.get("event_id"), "le.event_id", 64),
                "count": opt_int(o.get("count")),
                "pages": [as_int(p, "le.page", 1, 9999) for p in as_list(o.get("pages", []), "le.pages")][:200],
            })

    variant = ps.get("public_source_text_variant")
    verbatim = ps.get("quote_verbatim_check")
    return {
        "kind": "jiaoqu",
        "input_dir": str(input_dir),
        "created_local": opt_s(ps.get("created_local"), "created_local", 32),
        "title": s(ps.get("title"), "title", 240),
        "summary": s(ps.get("summary"), "summary", 3000),
        "issue_id": issue_id, "event_id": event_id, "revision_root": revision_root,
        "revision_root_key": revision_root_key, "event_year": event_year,
        "event_id_namespace": opt_s(ps.get("event_id_namespace"), "event_ns", 160),
        "citation_note": opt_s(ps.get("event_id_public_citation_note"), "citation_note", 600),
        "diff_policy": opt_s(ps.get("diff_policy"), "diff_policy", 600),
        "required_supp": s(ps.get("required_supplementary_materials"), "required_supp", 1200),
        "public_uncertainty": s(ps.get("uncertainty"), "uncertainty", 2400),
        "source_disclaimer": opt_s(ps.get("source_disclaimer"), "disclaimer", 1000),
        "variant_note": opt_s(variant.get("policy") if isinstance(variant, dict) else None, "variant.policy", 800),
        "verbatim_passed": isinstance(verbatim, dict) and verbatim.get("passed") is True,
        "sources": sources, "local_evidence": local_evidence,
        "rows": [{**r, "delta": delta_infos.get(r["fid"])} for r in rows],
        "table": table, "field_name": field_name, "target_count": target_count,
        "event": event, "replay": replay, "pins": pins, "self_receipt": self_receipt,
        "integrity": integrity, "input_hashes": input_hashes,
        "manifest_present": (input_dir / "manifest.json").is_file(),
    }


# ---------------------------------------------------------------------------
# Leshan 1954-1955 父码候选（master research/leshan-1954-1955-parent-code）
# ---------------------------------------------------------------------------

LESHAN_EVENT_ID = "EV_1953_0024"


def _leshan_qa_attribution(input_dir: Path) -> list[dict[str, Any]]:
    """从名录节选 CSV 解析眉山县 1954/1955 的 QA 标注归因。

    “父码前4位断裂”来自增强名录 _qa_pin_id（roster_with_issues_*），
    不是不含 _qa_issues 列的普通原名录 _source_pin_id（roster_1954/1955）。
    """
    fp = input_dir / "witnesses" / "roster_excerpt_1953_1956.csv"
    if not fp.is_file():
        return []
    text = fp.read_text(encoding="utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    out: list[dict[str, Any]] = []
    for row in reader:
        year = (row.get("year") or "").strip()
        name = (row.get("县级") or row.get("地名") or "").strip()
        if year in ("1954", "1955") and name == "眉山县":
            qa_issues = (row.get("_qa_issues") or "").strip()
            qa_pin = (row.get("_qa_pin_id") or "").strip()
            src_pin = (row.get("_source_pin_id") or "").strip()
            out.append({
                "year": int(year),
                "name": name,
                "county_code": (row.get("县级码") or row.get("区划码") or "").strip()[:12],
                "parent_code": (row.get("地级码") or "").strip()[:12],
                "qa_issues": qa_issues,
                "qa_pin_id": qa_pin,
                "source_pin_id": src_pin,
                "source_row": (row.get("_row") or "").strip()[:12],
                "position_usage": (row.get("_position_usage") or "").strip()[:120],
                "enhanced_relpath": "early/rosters_with_issues/roster_T%s_with_issues.csv" % year,
                "ordinary_relpath": "rosters/%s/primary/roster_T%s.csv" % (year, year),
            })
    return out


def load_leshan(input_dir: Path, loaded: dict[str, tuple[Any, bytes]], integrity: str,
                input_hashes: list[dict[str, Any]]) -> dict[str, Any]:
    man = as_obj(loaded["MANIFEST.json"][0], "MANIFEST")
    patch = as_obj(loaded["patch/patch_spec.json"][0], "patch_spec")
    expected = as_obj(loaded["witnesses/expected_state.json"][0], "expected_state")
    chron = as_obj(loaded["witnesses/chronology_event_EV_1953_0024.json"][0], "chronology")
    review_req = as_obj(loaded["witnesses/review_required.json"][0], "review_required")
    uncertainty = as_obj(loaded["witnesses/uncertainty.json"][0], "uncertainty")
    source_facts = as_obj(loaded["witnesses/source_facts.json"][0], "source_facts")
    shots = as_obj(loaded["witnesses/screenshot_locators.json"][0], "screenshot_locators")
    sources_doc = as_obj(loaded["sources.json"][0], "sources")

    assert_research_flags(patch, "patch_spec")
    assert_no_mutation(patch, "patch_spec")
    if patch.get("applied") is not False or patch.get("apply_allowed") is not False:
        raise UnsafeError("patch_spec 必须 applied=false / apply_allowed=false")
    if review_req.get("apply_allowed") is not False or review_req.get("publish_allowed") is not False:
        raise UnsafeError("review_required 必须禁止应用/发布")
    if review_req.get("review_required") is not True or review_req.get("independent_review_required") is not True:
        raise UnsafeError("leshan 候选必须保持 review_required / independent_review_required=true")

    package_id = s(man.get("package_id"), "package_id", 160)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{2,160}", package_id):
        raise UnsafeError("package_id 非法")
    event_id = LESHAN_EVENT_ID
    # 年表见证必须是 EV_1953_0024。
    chron_event = as_obj(chron.get("event"), "chron.event")
    chron_inner = as_obj(chron_event.get("event"), "chron.event.event")
    if chron_inner.get("event_id") != event_id:
        raise IntegrityError("年表见证 event_id 不是 %s" % event_id)

    # ---- 4 行 12 字段 ----
    targets_raw = as_list(patch.get("targets"), "patch.targets")
    operations = as_obj(patch.get("operations"), "patch.operations")
    fwd_ops = as_list(operations.get("forward"), "operations.forward")
    rev_ops = as_list(operations.get("reverse"), "operations.reverse")
    rows: list[dict[str, Any]] = []
    total_fields = 0
    for i, t in enumerate(targets_raw):
        o = as_obj(t, "target[%d]" % i)
        fields = as_obj(o.get("fields"), "target.fields")
        field_list: list[dict[str, str]] = []
        for fname, change in fields.items():
            c = as_obj(change, "field." + str(fname))
            before = opt_s(c.get("before"), "before", 40)
            after = opt_s(c.get("after"), "after", 40)
            if not before or not after or before == after:
                raise IntegrityError("目标字段前后值缺失或相同：%s" % fname)
            if not re.fullmatch(r"[\w\u4e00-\u9fff]{1,30}", str(fname)):
                raise UnsafeError("字段名非法：%s" % fname)
            field_list.append({"field": str(fname), "before": before, "after": after})
        total_fields += len(field_list)
        rows.append({
            "key": s(o.get("key"), "target.key", 120),
            "year": as_int(o.get("year"), "target.year", 1900, 2100),
            "level": s(o.get("level"), "target.level", 32),
            "table": s(o.get("table"), "target.table", 64),
            "fid": as_int(o.get("source_fid"), "target.fid", 1, 10**9),
            "name": s(o.get("name"), "target.name", 64),
            "operation": opt_s(o.get("operation"), "target.operation", 64),
            "fields": field_list,
            "rationale": opt_s(o.get("rationale"), "target.rationale", 800),
            "root_cause_role": opt_s(o.get("root_cause_role"), "target.role", 200),
            "issue_refs": [opt_s(x, "issue_ref", 120) for x in as_list(o.get("issue_refs", []), "issue_refs")][:40],
        })
    if len(rows) != 4:
        raise IntegrityError("leshan 必须是 4 个目标行，实际 %d" % len(rows))
    if total_fields != 12:
        raise IntegrityError("leshan 必须是 12 个字段变更，实际 %d" % total_fields)
    if len(fwd_ops) != 4 or len(rev_ops) != 4:
        raise IntegrityError("forward/reverse 操作必须各 4 条")

    # ---- 年表正文 vs dots 索引：两层未核标记分列 ----
    dots_row = chron_event.get("dots_index_row")
    dots = as_obj(dots_row, "chron.dots_index_row") if isinstance(dots_row, dict) else {}
    chronology_layers = {
        "body": {
            "label": "原始年表正文（chronology_csv）",
            "pin_id": opt_s(chron.get("source_pin_id"), "chron.source_pin_id", 64) or "chronology_csv",
            "relpath": opt_s(chron_event.get("source_relpath"), "chron.relpath", 200),
            "description": opt_s(chron_inner.get("description"), "chron.description", 400),
            "doc_ref": opt_s(chron_inner.get("doc_ref"), "chron.doc_ref", 120),
            "data_row": opt_int(chron_inner.get("_data_row_index_1based"), 1, 10**6),
            "source_sha256": opt_s(chron_event.get("source_file_sha256"), "chron.sha", 64),
            "original_document_status": opt_s(chron_event.get("original_document_status"), "chron.ods", 64),
            "review_state": opt_s(chron_event.get("review_state"), "chron.rs", 64),
            "note": opt_s(chron_event.get("note"), "chron.note", 600),
        },
        "dots": {
            "label": "dots 原始事件索引（dots_csv）",
            "pin_id": opt_s(chron.get("dots_pin_id"), "chron.dots_pin_id", 64) or "dots_csv",
            "index_source_row": opt_s(dots.get("source_row"), "dots.source_row", 20),
            "description": opt_s(dots.get("description"), "dots.description", 400),
            "doc_ref": opt_s(dots.get("doc_ref"), "dots.doc_ref", 120),
            "source_sha256": opt_s(dots.get("source_sha256"), "dots.sha", 64),
            "original_document_status": opt_s(dots.get("original_document_status"), "dots.ods", 64),
            "review_state": opt_s(dots.get("review_state"), "dots.rs", 64),
            "effective_date": opt_s(dots.get("effective_date"), "dots.eff", 40),
            "implementation_date": opt_s(dots.get("implementation_date"), "dots.impl", 40),
            "snapshot_applied": opt_s(dots.get("snapshot_applied"), "dots.snap", 40),
        },
        "witness_note": opt_s(chron.get("note"), "chron.witness_note", 600),
    }

    # ---- QA 标注归因：增强名录 ----
    qa_attribution = _leshan_qa_attribution(input_dir)

    # ---- 图定位 ----
    images: list[dict[str, Any]] = []
    for i, img in enumerate(as_list(shots.get("images"), "screenshots.images")):
        o = as_obj(img, "image[%d]" % i)
        vr = o.get("visual_read") if isinstance(o.get("visual_read"), dict) else {}
        images.append({
            "id": opt_s(o.get("id"), "img.id", 80),
            "year": opt_int(o.get("year"), 1900, 2100),
            "level": opt_s(o.get("level"), "img.level", 32),
            "relpath": opt_s(o.get("relpath"), "img.relpath", 200),
            "mainline_sha256": opt_s(o.get("mainline_sha256"), "img.sha", 64),
            "dimensions": [opt_int(x, 1, 100000) for x in as_list(o.get("dimensions", []), "img.dim")][:2],
            "copy_in_package": o.get("copy_in_package") is True,
            "observed": opt_s(vr.get("observed"), "img.observed", 900),
            "limitations": opt_s(vr.get("limitations"), "img.limitations", 700),
        })

    # ---- 源钉（逻辑根参数 + 根相对路径，无盘符） ----
    pins: list[dict[str, Any]] = []
    for i, p in enumerate(as_list(sources_doc.get("pins"), "sources.pins")):
        o = as_obj(p, "pin[%d]" % i)
        pid = opt_s(o.get("id"), "pin.id", 80)
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", pid or ""):
            raise UnsafeError("leshan pin id 非法")
        pins.append({
            "id": pid,
            "role_zh": PIN_ROLE_ZH.get(opt_s(o.get("role"), "pin.role", 80), "候选包源钉"),
            "root_param": opt_s(o.get("root"), "pin.root", 64),
            "relpath": opt_s(o.get("relpath"), "pin.relpath", 240),
            "sha256": opt_s(o.get("sha256"), "pin.sha", 64),
            "bytes": opt_int(o.get("bytes"), 0, 10**12) or 0,
        })
    # 年表正文/dots 索引分别绑定各自源钉文件（dots 索引文件自身 sha，非复用年表源 sha）。
    pin_by_id = {p["id"]: p for p in pins}
    if chronology_layers["body"].get("pin_id") in pin_by_id:
        chronology_layers["body"]["file_relpath"] = pin_by_id[chronology_layers["body"]["pin_id"]]["relpath"]
        chronology_layers["body"]["file_sha256"] = pin_by_id[chronology_layers["body"]["pin_id"]]["sha256"]
    if chronology_layers["dots"].get("pin_id") in pin_by_id:
        chronology_layers["dots"]["file_relpath"] = pin_by_id[chronology_layers["dots"]["pin_id"]]["relpath"]
        chronology_layers["dots"]["file_sha256"] = pin_by_id[chronology_layers["dots"]["pin_id"]]["sha256"]

    # ---- 回滚/预期状态 ----
    rollback = {
        "row_count": opt_int(expected.get("row_count")),
        "non_target_row_count": opt_int(expected.get("non_target_row_count")),
        "target_keys": [opt_s(x, "target_key", 120) for x in as_list(expected.get("target_keys", []), "target_keys")],
        "before_file_sha256": opt_s(expected.get("sample_before_file_sha256"), "before_file_sha", 64),
        "after_file_sha256": opt_s(expected.get("sample_after_file_sha256"), "after_file_sha", 64),
        "before_canonical_sha256": opt_s(expected.get("sample_before_canonical_sha256"), "before_canon", 64),
        "after_canonical_sha256": opt_s(expected.get("sample_after_canonical_sha256"), "after_canon", 64),
        "non_target_sha_before": opt_s(expected.get("non_target_canonical_sha256_before"), "nt_before", 64),
        "non_target_sha_after": opt_s(expected.get("non_target_canonical_sha256_after"), "nt_after", 64),
        "rollback_restores_before_sha256": opt_s(expected.get("rollback_restores_before_file_sha256"), "rb_sha", 64),
        "forward_ops": len(fwd_ops), "reverse_ops": len(rev_ops),
        "source_gpkg_modified": patch.get("source_modified") is True,
        "geometry_changed": patch.get("geometry_changed") is True,
        "rollbackable": patch.get("original_values_rollbackable") is True,
    }

    uncertainties: list[dict[str, str]] = []
    for i, u in enumerate(as_list(uncertainty.get("uncertainties"), "uncertainty.list")):
        o = as_obj(u, "u[%d]" % i)
        uncertainties.append({
            "id": opt_s(o.get("id"), "u.id", 20),
            "topic": opt_s(o.get("topic"), "u.topic", 120),
            "statement": opt_s(o.get("statement"), "u.statement", 900),
            "impact": opt_s(o.get("impact"), "u.impact", 600),
            "next": opt_s(o.get("next"), "u.next", 600),
        })

    blocked = [opt_s(x, "blocked", 120) for x in as_list(review_req.get("blocked_actions", []), "blocked")]
    required_before = [opt_s(x, "req", 300) for x in as_list(review_req.get("required_before_any_apply", []), "required")]

    self_receipt = None
    sr_path = input_dir / "receipts" / "verification_self_contained.json"
    if sr_path.is_file():
        sr, _ = read_json(sr_path, "leshan self receipt")
        sr = as_obj(sr, "leshan self receipt")
        self_receipt = {
            "status": opt_s(sr.get("status"), "sr.status", 80),
            "independent_review_signed": sr.get("independent_review_signed") is True,
            "self_review_passed": sr.get("self_review_passed") is True,
            "checks_total": opt_int(sr.get("checks_total")),
            "checks_passed": opt_int(sr.get("checks_passed")),
            "checks_failed": opt_int(sr.get("checks_failed")),
            "note": "候选包自检（PASS_SELF_CONTAINED），但 independent_review_signed=false、self_review_passed=false；不是独立验收。",
        }

    return {
        "kind": "leshan",
        "input_dir": str(input_dir),
        "created_local": opt_s(man.get("generated_utc"), "generated_utc", 40),
        "title": "1954–1955 乐山专区父码研究修订候选（4 行 12 字段，本地只读审阅）",
        "summary": opt_s(patch.get("scope_statement"), "scope_statement", 1200),
        "package_id": package_id,
        "issue_id": package_id,
        "event_id": event_id,
        "revision_root": package_id,
        "revision_root_key": opt_s(man.get("payload_set_sha256"), "payload_sha", 80),
        "event_year": 1953,
        "status": opt_s(man.get("status"), "man.status", 120),
        "not_formal_historical_code": man.get("not_formal_historical_code") is True,
        "payload_set_sha256": opt_s(man.get("payload_set_sha256"), "payload_sha2", 80),
        "file_count": opt_int(man.get("file_count")),
        "rows": rows, "total_fields": total_fields,
        "chronology": chronology_layers,
        "qa_attribution": qa_attribution,
        "images": images, "pins": pins, "rollback": rollback,
        "uncertainties": uncertainties, "blocked_actions": blocked,
        "required_before_apply": required_before,
        "confidence": opt_s(source_facts.get("confidence"), "confidence", 900),
        "historical_identity": opt_s(source_facts.get("historical_identity"), "hist_id", 600),
        "coding_convention": opt_s(source_facts.get("coding_convention"), "coding", 900),
        "defect_localization": opt_s(source_facts.get("defect_localization"), "defect", 900),
        "no_public_citation": sources_doc.get("no_public_citation") is True,
        "sources_note": opt_s(sources_doc.get("note"), "sources.note", 800),
        "self_receipt": self_receipt,
        "integrity": integrity, "input_hashes": input_hashes,
        "manifest_present": (input_dir / "MANIFEST.json").is_file(),
    }


def detect_and_load(input_dir: Any) -> dict[str, Any]:
    if not isinstance(input_dir, BlobPath):
        input_dir = Path(input_dir).expanduser().resolve()
    if not input_dir.is_dir():
        raise InputError("输入候选目录不存在：%s" % input_dir)
    loaded: dict[str, tuple[Any, bytes]] = {}

    is_jiaoqu = (input_dir / "public-summary.json").is_file() and (input_dir / "issue.json").is_file()
    is_leshan = (input_dir / "MANIFEST.json").is_file() and (input_dir / "patch" / "patch_spec.json").is_file()

    if is_jiaoqu:
        names = ["public-summary.json", "issue.json", "deltas.json", "source-pins.json",
                 "replay-results.json", "verification-receipt.json", "pending-review.json"]
        for name in names:
            if (input_dir / name).is_file():
                loaded[name] = read_json(input_dir / name, name)
        integrity, hashes = verify_package_integrity(input_dir, loaded)
        return load_jiaoqu(input_dir, loaded, integrity, hashes)

    if is_leshan:
        names = [
            "MANIFEST.json", "sources.json",
            "patch/patch_spec.json",
            "witnesses/expected_state.json",
            "witnesses/chronology_event_EV_1953_0024.json",
            "witnesses/review_required.json",
            "witnesses/uncertainty.json",
            "witnesses/source_facts.json",
            "witnesses/screenshot_locators.json",
            "receipts/verification_self_contained.json",
        ]
        for name in names:
            fp = input_dir / name
            if fp.is_file():
                loaded[name] = read_json(fp, name)
        integrity, hashes = verify_package_integrity(input_dir, loaded)
        return load_leshan(input_dir, loaded, integrity, hashes)

    raise InputError("无法识别候选包类型（缺少 jiaoqu public-summary/issue 或 leshan MANIFEST/patch_spec）：%s" % input_dir.name)


# ---------------------------------------------------------------------------
# 渲染：样式、页面壳、独立回执状态、列表页
# ---------------------------------------------------------------------------

STYLE = """
:root{--ink:#142b36;--muted:#566a74;--paper:#f4f1e9;--card:#fffdf8;--alt:#fbf8f0;--line:#d6cebe;--strong:#b4a88f;--teal:#075e59;--teal-soft:#e7f4f1;--amber:#744708;--amber-soft:#fff4df;--red:#872525;--red-soft:#fdecec;--green:#1b5c34;--green-soft:#e9f6ee;--focus:#0b63a8;--radius:10px;--shadow:0 1px 2px rgba(20,40,50,.06)}
*{box-sizing:border-box}
html{scroll-behavior:smooth}
body{margin:0;background:var(--paper);color:var(--ink);font-family:"Noto Sans SC","PingFang SC","Microsoft YaHei",system-ui,-apple-system,"Segoe UI",sans-serif;font-size:15.5px;line-height:1.68;-webkit-text-size-adjust:100%}
a{color:var(--teal);text-underline-offset:2px}a:hover{text-decoration-thickness:2px}
a:focus-visible,summary:focus-visible{outline:3px solid var(--focus);outline-offset:2px;border-radius:4px}
h1,h2,h3,h4{line-height:1.35;margin:0 0 .55em}h1{font-size:clamp(22px,4.2vw,31px)}h2{font-size:clamp(18px,2.8vw,22px)}h3{font-size:16.5px}h4{font-size:14px;margin-bottom:.45em}
p{margin:0 0 .8em}p:last-child{margin-bottom:0}
code,.mono{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,"Liberation Mono",monospace;font-size:.88em}
code{overflow-wrap:anywhere;word-break:break-word}
.wrap{width:min(1160px,100%);margin:0 auto;padding-left:18px;padding-right:18px}
.skip{position:absolute;left:12px;top:-48px;z-index:20;background:var(--ink);color:#fff;padding:8px 12px;border-radius:6px;text-decoration:none}.skip:focus{top:10px}
.site-head{background:#fffdf8;border-bottom:1px solid var(--line)}
.head-row{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px 16px;padding-top:12px;padding-bottom:12px}
.brand{display:flex;align-items:baseline;flex-wrap:wrap;gap:4px 10px}.brand-mark{font-weight:800;letter-spacing:.04em;color:var(--teal);font-size:17px}.brand-sub{color:var(--muted);font-size:13px}
.head-badges{display:flex;flex-wrap:wrap;gap:6px}
.badge{display:inline-block;padding:2px 9px;border-radius:999px;border:1px solid transparent;font-size:12px;font-weight:700;line-height:1.55;white-space:nowrap}
.b-warn{background:var(--amber-soft);color:var(--amber);border-color:#e6c88e}.b-danger{background:var(--red-soft);color:var(--red);border-color:#e3b6b6}.b-neutral{background:#eef2f4;color:#354a55;border-color:#c8d3d8}.b-ok{background:var(--green-soft);color:var(--green);border-color:#a9d5ba}.b-info{background:var(--teal-soft);color:var(--teal);border-color:#a7d3cc}
main.wrap{padding-top:22px;padding-bottom:36px}
.hero{margin-bottom:20px}.eyebrow{color:var(--teal);font-size:12.5px;font-weight:700;letter-spacing:.06em;margin-bottom:6px}.lede{font-size:16px;color:#27404b;max-width:980px}
.meta-line{display:flex;flex-wrap:wrap;gap:6px 18px;color:var(--muted);font-size:13px;margin:6px 0 12px}
.status-strip{display:grid;grid-template-columns:repeat(auto-fit,minmax(165px,1fr));gap:8px;margin:14px 0}
.status-card{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:8px 11px;box-shadow:var(--shadow);min-width:0}
.status-k{display:block;color:var(--muted);font-size:11.5px;margin-bottom:2px}.status-card strong{display:block;font-size:13px;overflow-wrap:anywhere}
.t-danger{color:var(--red)!important}.t-warn{color:var(--amber)!important}.t-ok{color:var(--green)!important}
.danger-banner,.warn-banner,.ok-banner{border-radius:8px;padding:10px 13px;margin:10px 0;font-size:13.5px;overflow-wrap:anywhere}
.danger-banner{background:var(--red-soft);border:1px solid #dfb0b0;color:#571919}
.warn-banner{background:var(--amber-soft);border:1px solid #e2c28a;color:#553407}
.ok-banner{background:var(--green-soft);border:1px solid #a8d3b9;color:#164a2a}
.panel{background:var(--card);border:1px solid var(--line);border-radius:var(--radius);padding:16px 18px;margin:0 0 18px;box-shadow:var(--shadow);min-width:0}
.subpanel{border-top:1px dashed var(--strong);margin-top:14px;padding-top:12px}
.section-head{display:flex;flex-wrap:wrap;align-items:baseline;justify-content:space-between;gap:4px 16px;margin:0 0 10px}.section-head h2{margin-bottom:0}.section-head p{color:var(--muted);font-size:12.5px;margin:0}
.event-list{list-style:none;display:grid;gap:10px;margin:0;padding:0}
.event-card{display:block;color:inherit;text-decoration:none;background:var(--card);border:1px solid var(--line);border-left:5px solid var(--teal);border-radius:var(--radius);padding:13px 15px;box-shadow:var(--shadow);transition:border-color .12s,background .12s,transform .12s}
.event-card:hover{background:#f6fbfa;border-color:var(--teal);transform:translateY(-1px)}.event-card:focus-visible{outline:3px solid var(--focus);outline-offset:2px}
.event-card-head{display:flex;flex-wrap:wrap;align-items:center;gap:6px 10px;margin-bottom:4px}.event-title{font-size:16px;font-weight:700;color:var(--ink);margin:0}
.event-meta{display:flex;flex-wrap:wrap;gap:4px 16px;color:var(--muted);font-size:13px;margin:4px 0 8px;overflow-wrap:anywhere}
.event-foot{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:6px 12px;font-size:12.5px;color:var(--muted)}.event-open{color:var(--teal);font-weight:700;white-space:nowrap}
.plain-list{margin:0;padding-left:1.25em}.plain-list li{margin:.35em 0;overflow-wrap:anywhere}
.crumbs{display:flex;flex-wrap:wrap;align-items:center;gap:6px 10px;font-size:13px;color:var(--muted);margin-bottom:14px;overflow-wrap:anywhere}.back-link{font-weight:700;text-decoration:none}.back-link:hover{text-decoration:underline}.sep{color:var(--strong)}
.compare-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(250px,1fr));gap:10px;margin:8px 0 12px}
.compare-card{background:var(--alt);border:1px solid var(--line);border-radius:8px;padding:12px 13px;min-width:0}.compare-card p{font-size:13.5px}.compare-warn{background:var(--amber-soft);border-color:#e2c28a}.compare-ok{background:var(--teal-soft);border-color:#a9d3cc}
blockquote{margin:6px 0 9px;padding:7px 11px;border-left:3px solid var(--strong);background:rgba(255,255,255,.7);border-radius:0 6px 6px 0;overflow-wrap:anywhere}.compare-warn blockquote{border-left-color:var(--amber)}
.note-box{background:#f0f4f6;border:1px solid #ccd7dc;border-radius:8px;padding:9px 12px;font-size:13px}
.callout{background:var(--alt);border:1px solid var(--line);border-radius:8px;padding:10px 12px;margin:0 0 10px;font-size:13.5px;overflow-wrap:anywhere}.callout-amber{background:var(--amber-soft);border-color:#e3c58e}.callout p{margin:0}
.kv{display:grid;gap:6px 14px;margin:0 0 10px}.kv>div{min-width:0}.kv dt{color:var(--muted);font-size:11.5px;margin:0}.kv dd{margin:1px 0 0;font-size:13px;overflow-wrap:anywhere}.kv-2{grid-template-columns:repeat(auto-fit,minmax(240px,1fr))}.kv-4{grid-template-columns:repeat(auto-fit,minmax(180px,1fr))}
.event-facts{background:var(--alt);border:1px solid var(--line);border-radius:8px;padding:10px 12px}
.source-list{display:grid;gap:10px}
.source-item{background:var(--alt);border:1px solid var(--line);border-radius:8px;padding:10px 12px;min-width:0}
.source-head{display:flex;flex-wrap:wrap;align-items:baseline;gap:4px 8px;margin-bottom:3px}
.source-id{display:inline-block;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:11px;font-weight:700;color:var(--teal);background:var(--teal-soft);border:1px solid #b3d9d3;border-radius:4px;padding:0 5px;white-space:nowrap}
.source-title{font-weight:700;font-size:14px}.source-title a{overflow-wrap:anywhere}
.source-meta,.source-note{color:var(--muted);font-size:12px;margin:0 0 4px;overflow-wrap:anywhere}
.source-locator{font-size:12.5px;margin:0 0 4px;overflow-wrap:anywhere}.source-item blockquote{font-size:13.5px;margin:5px 0}
.source-url{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:11.5px;color:#3a515c;overflow-wrap:anywhere;word-break:break-all}
.verbatim-note{background:#f3f6f7;border:1px solid #c9d5da;border-radius:8px;padding:9px 12px;font-size:12.5px;margin:10px 0 0;overflow-wrap:anywhere}
.row-list{display:grid;gap:14px}
.row-card{background:var(--card);border:1px solid var(--line);border-radius:var(--radius);padding:14px 16px;box-shadow:var(--shadow);scroll-margin-top:14px;min-width:0}
.row-head{display:flex;flex-wrap:wrap;align-items:baseline;gap:5px 12px;padding-bottom:9px;margin-bottom:11px;border-bottom:1px solid var(--line)}
.row-index{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12px;color:var(--muted)}.row-title{font-size:15.5px;font-weight:800}.row-place{color:#2b4652;font-size:13.5px}
.row-tags{display:inline-flex;flex-wrap:wrap;gap:5px;margin-left:auto}
.tag{display:inline-block;font-size:11.5px;color:#364d58;background:#edf2f4;border:1px solid #cbd6db;border-radius:5px;padding:1px 6px;white-space:nowrap}
.remark-pair{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;margin-bottom:11px}
.remark{border:1px solid var(--line);border-radius:8px;padding:9px 11px;min-width:0}.remark.before{background:var(--amber-soft);border-color:#e4c58d}.remark.after{background:var(--teal-soft);border-color:#a9d3cc}.remark p{font-size:13.5px;overflow-wrap:anywhere;margin:0}
.label{display:block;font-size:11.5px;font-weight:700;color:var(--muted);margin-bottom:3px}
.row-grid{display:grid;grid-template-columns:minmax(0,1.08fr) minmax(0,.92fr);gap:12px;margin-bottom:10px}
.mini-block{background:var(--alt);border:1px solid var(--line);border-radius:8px;padding:10px 12px;min-width:0}.mini-block h4{color:#2c4652;font-size:12.5px;margin-bottom:7px}
.row-source-list{display:grid;gap:8px}.row-source{padding-top:6px;border-top:1px dashed var(--line)}.row-source:first-child{border-top:0;padding-top:0}.row-source .source-title{font-size:12.8px}.row-source .source-meta,.row-source .quote,.row-source .source-locator{font-size:12px}.row-source blockquote{margin:3px 0 0;padding:4px 8px;font-size:12.3px}
.uncertainty-line{font-size:12.5px;background:#f2f5f6;border-left:3px solid #788f99;border-radius:0 6px 6px 0;padding:7px 10px;margin:0 0 8px;overflow-wrap:anywhere}
details.audit-details{border:1px solid var(--line);border-radius:8px;background:#fbfbf8}
details.audit-details>summary{cursor:pointer;padding:8px 11px;font-size:12.8px;font-weight:700;color:#324b56;border-radius:8px}
details.audit-details[open]>summary{border-bottom:1px solid var(--line);border-radius:8px 8px 0 0}
.audit-body{padding:11px 12px 12px;font-size:12.5px;overflow-wrap:anywhere}.audit-body h3{font-size:13.5px;margin:14px 0 6px}.audit-body h3:first-child{margin-top:0}.audit-body .kv dt{font-size:11px}.audit-body .kv dd{font-size:12px}
.kv-line{margin:0 0 6px;line-height:1.6}
.hash{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:11px;color:#2f454f;background:#eef2f3;border-radius:4px;padding:1px 4px;overflow-wrap:anywhere;word-break:break-all}
.pin-chips{display:flex;flex-wrap:wrap;gap:4px;margin-top:4px}.pin-chip{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:10.5px;background:#edf2f4;border:1px solid #cbd6db;border-radius:4px;padding:0 4px;color:#344b56}
.muted{color:var(--muted);font-size:12.5px}
.table-wrap{overflow-x:auto;border:1px solid var(--line);border-radius:8px;margin:6px 0 10px;background:#fff}
table.grid{border-collapse:collapse;width:100%;min-width:640px;font-size:12px}
table.grid th,table.grid td{text-align:left;vertical-align:top;padding:6px 8px;border-bottom:1px solid #e4ded2}
table.grid th{background:#f0f3f4;color:#354d58;font-size:11.5px;white-space:nowrap}table.grid tr:last-child td{border-bottom:0}
td.hash-cell{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:10.5px;word-break:break-all;min-width:230px}
details.page-details{border:1px solid var(--line);border-radius:8px;background:var(--alt);margin:8px 0}
details.page-details>summary{cursor:pointer;padding:10px 13px;font-weight:700;font-size:13.5px;color:#29444f}
details.page-details[open]>summary{border-bottom:1px solid var(--line)}
details.page-details>.audit-body{padding:12px 14px 14px}
details.field-details{border:1px solid var(--line);border-radius:8px;background:var(--alt);margin:8px 0}
details.field-details>summary{cursor:pointer;padding:9px 12px;font-weight:700;font-size:13.5px;color:#29444f}
details.field-details[open]>summary{border-bottom:1px solid var(--line)}
details.field-details>.audit-body{padding:11px 13px}
.site-foot{border-top:1px solid var(--line);background:#efece3;padding:16px 0 22px;color:var(--muted);font-size:12.5px}.site-foot p{margin:0 0 6px}
.foot-meta{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:11px;overflow-wrap:anywhere}
@media(max-width:820px){body{font-size:15px}.remark-pair,.row-grid{grid-template-columns:minmax(0,1fr)}.row-tags{margin-left:0;width:100%}.panel{padding:13px}.row-card{padding:12px}.wrap{padding-left:12px;padding-right:12px}}
@media(max-width:480px){.status-strip{grid-template-columns:repeat(2,minmax(0,1fr))}.status-card{padding:7px 8px}.head-row{align-items:flex-start}.badge{font-size:11px;padding:1px 7px}}
@media print{body{background:#fff}.site-head,.site-foot,.skip{display:none}.panel,.row-card,.event-card{box-shadow:none;break-inside:avoid}}
"""

BASE_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex,nofollow,noarchive">
<meta name="referrer" content="no-referrer">
<meta name="color-scheme" content="light">
<title>{{PAGE_TITLE}}</title>
<style>
{{STYLE}}
</style>
</head>
<body>
<a class="skip" href="#main">跳到正文</a>
<header class="site-head">
  <div class="wrap head-row">
    <div class="brand"><span class="brand-mark">CTAmap</span><span class="brand-sub">内部研究审阅预览</span></div>
    <div class="head-badges" aria-label="页面属性">
      <span class="badge b-warn">研究候选</span>
      <span class="badge b-danger">禁止正式公开</span>
      <span class="badge b-neutral">非公开可检索</span>
    </div>
  </div>
</header>
<main id="main" class="wrap" tabindex="-1">
{{BODY}}
</main>
<footer class="site-foot">
  <div class="wrap">
    <p><strong>内部研究预览，非公开可检索。</strong>本页为本地回环静态生成页，不进入公开站点、正式事件索引或搜索引擎。</p>
    <p>本页不加载脚本、外部字体或图片；研究候选不是行政沿革、不是法定历史代码，禁止正式公开。</p>
    <p class="foot-meta">{{FOOT_META}}</p>
  </div>
</footer>
</body>
</html>
"""


def fill(text: str, values: dict[str, str]) -> str:
    def repl(m: re.Match[str]) -> str:
        k = m.group(1)
        if k not in values:
            raise GenError("模板占位符缺失：%s" % k)
        return values[k]
    return PLACEHOLDER_RE.sub(repl, text)


def wrap_page(title: str, body: str, foot: str) -> str:
    return fill(BASE_HTML, {"PAGE_TITLE": esc(title), "STYLE": STYLE, "BODY": body, "FOOT_META": esc(foot)})


SENSITIVE_OUTPUT_TOKENS = (
    "candidate_work_dir", "reviewed_package", "f_bare_repo", "review_evidence",
    "shengshixian", "administrator", "jiaoqu-cited-independent", "leshan-independent",
    "reviewer_role", "sign_admission",
)


def assert_safe_output(page: str, label: str) -> None:
    low = page.lower()
    if "<script" in low:
        raise UnsafeError("%s 输出含脚本标签，已拒绝" % label)
    if has_host_path(page):
        raise UnsafeError("%s 输出含宿主机绝对路径/根挂载，已拒绝" % label)
    for tok in SENSITIVE_OUTPUT_TOKENS:
        if tok in low:
            raise UnsafeError("%s 输出含敏感/内部字段标记，已拒绝：%s" % (label, tok))


# ---------------------------------------------------------------------------
# 主线读取（git 只读 / 目录树）与内存包视图（供现有解析器复用）
# ---------------------------------------------------------------------------

class BlobPath:
    """把 {包内相对路径: bytes} 伪装成只读 Path，供现有解析器复用。"""

    def __init__(self, files: dict[str, bytes], rel: str = ""):
        self._files = files
        self._rel = rel.strip("/")

    @property
    def name(self) -> str:
        return self._rel.rsplit("/", 1)[-1] if self._rel else ""

    def __truediv__(self, other: Any) -> "BlobPath":
        o = str(other)
        if o.startswith("/") or "\\" in o or ".." in o.split("/"):
            raise ValueError("非法相对路径")
        rel = (self._rel + "/" + o).strip("/") if self._rel else o.strip("/")
        return BlobPath(self._files, rel)

    def is_file(self) -> bool:
        return self._rel in self._files

    def is_dir(self) -> bool:
        if not self._rel:
            return True
        p = self._rel + "/"
        return any(k.startswith(p) for k in self._files)

    def exists(self) -> bool:
        return self.is_file() or self.is_dir()

    def read_bytes(self) -> bytes:
        if self._rel not in self._files:
            raise FileNotFoundError(self._rel)
        return self._files[self._rel]

    def read_text(self, encoding: str = "utf-8", errors: str = "strict") -> str:
        return self.read_bytes().decode(encoding, errors)

    def iterdir(self) -> list["BlobPath"]:
        prefix = (self._rel + "/") if self._rel else ""
        names = set()
        for k in self._files:
            if k.startswith(prefix):
                rest = k[len(prefix):]
                if rest:
                    names.add(rest.split("/", 1)[0])
        return [BlobPath(self._files, (self._rel + "/" + n).strip("/") if self._rel else n) for n in sorted(names)]

    def expanduser(self) -> "BlobPath":
        return self

    def resolve(self) -> "BlobPath":
        return self

    def __str__(self) -> str:
        return self._rel or "."


class GitMainline:
    """只读 git 主线：只执行 rev-parse/ls-tree/cat-file/merge-base，绝不写入。"""

    def __init__(self, git_dir: str, ref: str = "master"):
        self.git_dir = str(Path(git_dir).expanduser().resolve())
        self.ref = ref
        self.commit = self._out(["rev-parse", "--verify", ref + "^{commit}"]).decode().strip()
        self._pkg_cache: dict[str, dict[str, bytes]] = {}

    def _run(self, args: list[str]) -> subprocess.CompletedProcess:
        cmd = ["git", "--git-dir=" + self.git_dir, "-c", "core.quotepath=false"] + args
        return subprocess.run(cmd, capture_output=True)

    def _out(self, args: list[str]) -> bytes:
        r = self._run(args)
        if r.returncode != 0:
            raise InputError("主线 git 只读命令失败（未写入仓库）")
        return r.stdout

    def read_package(self, prefix: str) -> dict[str, bytes]:
        prefix = prefix.rstrip("/") + "/"
        if prefix in self._pkg_cache:
            return self._pkg_cache[prefix]
        out = self._out(["ls-tree", "-r", "-z", self.commit, "--", prefix])
        result: dict[str, bytes] = {}
        for rec in out.split(b"\0"):
            if not rec:
                continue
            meta, path = rec.split(b"\t", 1)
            _mode, typ, oid = meta.decode().split()
            if typ != "blob":
                continue
            result[path.decode("utf-8")] = self._out(["cat-file", "blob", oid])
        self._pkg_cache[prefix] = result
        return result

    def base_info(self, base_commit: str, prefix: str) -> dict[str, Any]:
        if not isinstance(base_commit, str) or not re.fullmatch(r"[0-9a-f]{7,64}", base_commit):
            return {"available": True, "exists": False, "is_ancestor": False, "base_prefix_count": None}
        exists = self._run(["cat-file", "-e", base_commit + "^{commit}"]).returncode == 0
        anc = exists and self._run(["merge-base", "--is-ancestor", base_commit, self.commit]).returncode == 0
        count = None
        if exists:
            out = self._out(["ls-tree", "-r", "--name-only", base_commit, "--", prefix.rstrip("/") + "/"])
            count = len([x for x in out.decode("utf-8").splitlines() if x.strip()])
        return {"available": True, "exists": exists, "is_ancestor": anc, "base_prefix_count": count}


class TreeMainline:
    """目录树模式（用于离线导出/测试）：--mainline-tree 指向含 research/ 的根。"""

    def __init__(self, root: str, commit_label: str = "tree-unpinned"):
        self.root = Path(root).expanduser().resolve()
        self.commit = commit_label
        self.ref = commit_label

    def read_package(self, prefix: str) -> dict[str, bytes]:
        base = self.root / prefix.rstrip("/")
        result: dict[str, bytes] = {}
        if not base.is_dir():
            return result
        for fp in sorted(base.rglob("*")):
            if fp.is_file():
                rel = fp.relative_to(self.root).as_posix()
                result[rel] = fp.read_bytes()
        return result

    def base_info(self, base_commit: str, prefix: str) -> dict[str, Any]:
        return {"available": False, "exists": None, "is_ancestor": None, "base_prefix_count": None}


# ---------------------------------------------------------------------------
# admission 逐文件核验（实证；不伪造签名/回执）
# ---------------------------------------------------------------------------

def _is_hex64(v: Any) -> bool:
    return isinstance(v, str) and bool(re.fullmatch(r"[0-9a-f]{64}", v))


def _safe_pkg_path(p: Any) -> bool:
    if not isinstance(p, str) or not p or len(p) > 300:
        return False
    if "\\" in p or p.startswith("/") or re.match(r"(?i)^[a-z]:", p):
        return False
    segs = p.split("/")
    if any(seg in ("", ".", "..") for seg in segs):
        return False
    if CONTROL_RE.search(p):
        return False
    return True


def _norm_research_prefix(p: Any) -> str | None:
    if not isinstance(p, str):
        return None
    s_ = p.strip().replace("\\", "/").strip("/")
    if not s_.startswith("research/") or ".." in s_.split("/"):
        return None
    if not re.fullmatch(r"research/[A-Za-z0-9._/-]+", s_):
        return None
    return s_


def _admission_kind(adm: dict[str, Any]) -> str | None:
    schema = str(adm.get("schema", "")).lower()
    if "jiaoqu" in schema:
        return "jiaoqu"
    if "leshan" in schema:
        return "leshan"
    text = json.dumps({k: adm.get(k) for k in ("package_dir", "approved_prefix", "reviewed_leaf")}, ensure_ascii=False)
    if "jiaoqu-1961-remarks" in text:
        return "jiaoqu"
    if "leshan-1954-1955-parent-code" in text:
        return "leshan"
    return None


def _new_verification(kind: str | None, expected: str, actual_sha: str, mainline: Any) -> dict[str, Any]:
    return {
        "mode": "admission", "kind": kind, "schema": "",
        "expected_sha256": expected, "expected_sha_format_ok": bool(re.fullmatch(r"[0-9a-fA-F]{64}", expected or "")),
        "actual_sha256": actual_sha, "sha_match": False,
        "prefix": None,
        "verdict": {"ok": False, "values": {}},
        "independence": {"ok": False, "checked": [], "missing": [], "violations": []},
        "boundaries": {"ok": False, "checked": [], "missing": [], "violations": []},
        "paths": {"ok": False, "approved_count": 0, "files_count": 0, "outside": [], "problems": []},
        "counts": {"ok": False, "files": 0, "approved_paths": 0, "declared_approved_file_count": None,
                   "declared_package_files_checked": None, "actual": 0},
        "file_checks": {"checked": 0, "matched": 0, "sha_mismatch": [], "bytes_mismatch": [],
                        "source_mismatch": [], "receipt_missing": [], "receipt_extra": [], "all_ok": False},
        "object_binding": {"status": "missing", "verified": [], "missing": [], "details": [], "indirect": [], "problems": []},
        "base": {"base_commit": None, "available": False, "exists": None, "is_ancestor": None,
                 "base_prefix_count": None, "ok": None},
        "signature": {"embedded": False, "note": "回执无内嵌签名字段/签名块；仅以外部固定 SHA 绑定原件（未伪造、未声称密码学验签）。"},
        "field_notes": [], "problems": [],
        "mainline_commit": getattr(mainline, "commit", ""),
        "state": "invalid", "detail": "", "banner_detail": "",
    }


def verify_admission(admission_path: Path, expected_sha: str, mainline: Any,
                     kind_hint: str | None = None) -> dict[str, Any]:
    path = Path(admission_path).expanduser()
    if not path.is_file():
        raise InputError("独立审签回执文件不存在：%s" % path.name)
    raw = path.read_bytes()
    actual_sha = sha256_bytes(raw)
    v = _new_verification(kind_hint, str(expected_sha or ""), actual_sha, mainline)
    if not v["expected_sha_format_ok"]:
        v["problems"].append("EXPECTED_SHA256_FORMAT_INVALID")
    v["sha_match"] = v["expected_sha_format_ok"] and actual_sha == v["expected_sha256"].lower()
    if v["expected_sha_format_ok"] and not v["sha_match"]:
        v["problems"].append("ADMISSION_SHA256_MISMATCH")

    try:
        adm = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        v["problems"].append("ADMISSION_JSON_INVALID")
        v["detail"] = "回执不是合法 UTF-8 JSON"
        return v
    if not isinstance(adm, dict):
        v["problems"].append("ADMISSION_NOT_OBJECT")
        v["detail"] = "回执不是 JSON 对象"
        return v

    kind = _admission_kind(adm) or kind_hint
    v["kind"] = kind
    v["schema"] = str(adm.get("schema", ""))[:120]
    if kind not in ("jiaoqu", "leshan"):
        v["problems"].append("UNKNOWN_ADMISSION_KIND")
        v["detail"] = "无法识别回执对应的研究包类型"
        return v

    # 结论字段
    vals = {k: adm.get(k) for k in ("admission", "status", "verdict") if k in adm}
    v["verdict"]["values"] = vals
    if not vals:
        v["problems"].append("MISSING_VERDICT_FIELDS")
    for k, val in vals.items():
        if not isinstance(val, str) or val.strip().upper() != "PASS":
            v["problems"].append("VERDICT_NOT_PASS:" + k)
    v["verdict"]["ok"] = bool(vals) and not any(p.startswith("VERDICT_") or p == "MISSING_VERDICT_FIELDS" for p in v["problems"])
    if "ok" not in adm:
        v["field_notes"].append("缺 ok 字段（以 admission/status/verdict=PASS 为准）")
    if "failures" not in adm:
        v["field_notes"].append("缺 failures 字段")

    # 独立性标记
    for key, want in (("independent", True), ("issued_by_independent_reviewer", True), ("author_candidate_used_as_basis", False)):
        if key not in adm:
            v["independence"]["missing"].append(key)
        elif adm.get(key) is not want:
            v["independence"]["violations"].append(key)
        else:
            v["independence"]["checked"].append(key)
    if v["independence"]["missing"]:
        v["problems"].append("MISSING_INDEPENDENCE_FIELDS")
    if v["independence"]["violations"]:
        v["problems"].append("INDEPENDENCE_MARKER_FAILED")
    v["independence"]["ok"] = not v["independence"]["missing"] and not v["independence"]["violations"]

    # 研究边界（不得声明应用/发布/正式/生产）
    for key, want in (("research_only", True), ("apply_allowed", False), ("publish_allowed", False),
                      ("formal_ingestion", False), ("production_release_authorized", False)):
        if key not in adm:
            v["boundaries"]["missing"].append(key)
        elif adm.get(key) is not want:
            v["boundaries"]["violations"].append(key)
        else:
            v["boundaries"]["checked"].append(key)
    for key, want in (("formal_application_performed", False), ("local_private_research_patch_only", True)):
        if key in adm and adm.get(key) is not want:
            v["boundaries"]["violations"].append(key)
    if v["boundaries"]["missing"]:
        v["problems"].append("MISSING_BOUNDARY_FIELDS")
    if v["boundaries"]["violations"]:
        v["problems"].append("BOUNDARY_VIOLATION")
    v["boundaries"]["ok"] = not v["boundaries"]["missing"] and not v["boundaries"]["violations"]

    # 审批前缀
    prefix = None
    if kind == "jiaoqu":
        prefix = _norm_research_prefix(adm.get("package_dir"))
        if not prefix:
            v["problems"].append("PACKAGE_DIR_FIELD_MISSING_OR_INVALID")
    else:
        ap = _norm_research_prefix(adm.get("approved_prefix"))
        rl = _norm_research_prefix(adm.get("reviewed_leaf"))
        if not ap and not rl:
            v["problems"].append("APPROVED_PREFIX_FIELD_MISSING_OR_INVALID")
        elif ap and rl and ap != rl:
            v["problems"].append("APPROVED_PREFIX_REVIEWED_LEAF_MISMATCH")
        prefix = ap or rl
    v["prefix"] = prefix
    prefix_slash = (prefix + "/") if prefix else None

    # 审批路径 / files
    approved = adm.get("approved_paths")
    files = adm.get("files")
    approved_list = approved if isinstance(approved, list) else []
    files_list = files if isinstance(files, list) else []
    if not isinstance(approved, list):
        v["problems"].append("MISSING_APPROVED_PATHS")
    if not isinstance(files, list):
        v["problems"].append("MISSING_FILES_LIST")
    v["paths"]["approved_count"] = len(approved_list)
    v["paths"]["files_count"] = len(files_list)

    approved_clean: list[str] = []
    for p in approved_list:
        if not _safe_pkg_path(p) or (prefix_slash and not p.startswith(prefix_slash)):
            v["paths"]["outside"].append(str(p)[:120])
        else:
            approved_clean.append(p)
    if len(set(approved_clean)) != len(approved_clean):
        v["paths"]["problems"].append("DUPLICATE_APPROVED_PATH")
    if v["paths"]["outside"]:
        v["paths"]["problems"].append("PATH_OUTSIDE_APPROVED_PREFIX_OR_UNSAFE")

    file_entries: list[dict[str, Any]] = []
    file_paths: list[str] = []
    for idx, ent in enumerate(files_list):
        if not isinstance(ent, dict):
            v["paths"]["problems"].append("FILE_ENTRY_NOT_OBJECT:%d" % idx)
            continue
        p = ent.get("path")
        if not _safe_pkg_path(p) or (prefix_slash and not p.startswith(prefix_slash)):
            v["paths"]["outside"].append(str(p)[:120])
            continue
        if not _is_hex64(ent.get("postimageSha256")):
            v["paths"]["problems"].append("POSTIMAGE_SHA_INVALID:%s" % p)
        if not isinstance(ent.get("bytes"), int) or isinstance(ent.get("bytes"), bool) or ent.get("bytes") < 0:
            v["paths"]["problems"].append("BYTES_INVALID:%s" % p)
        if "sourceSha256" in ent and not _is_hex64(ent.get("sourceSha256")):
            v["paths"]["problems"].append("SOURCE_SHA_INVALID:%s" % p)
        file_paths.append(p)
        file_entries.append(ent)
    if len(set(file_paths)) != len(file_paths):
        v["paths"]["problems"].append("DUPLICATE_FILE_PATH")
    if set(file_paths) != set(approved_clean):
        v["paths"]["problems"].append("APPROVED_PATHS_VS_FILES_MISMATCH")
    v["paths"]["ok"] = not v["paths"]["outside"] and not v["paths"]["problems"] and bool(prefix)
    if not v["paths"]["ok"]:
        v["problems"].append("APPROVAL_PATHS_FAILED")

    # 主线实际文件（按已解析 commit 只读读取）
    actual_map: dict[str, bytes] = {}
    if prefix:
        try:
            actual_map = mainline.read_package(prefix)
        except GenError as exc:
            v["problems"].append("MAINLINE_READ_FAILED")
            actual_map = {}
    actual_set = set(actual_map)
    receipt_set = set(file_paths)

    # 文件数
    approved_file_count = adm.get("approved_file_count")
    if not (isinstance(approved_file_count, int) and not isinstance(approved_file_count, bool)):
        approved_file_count = None
    verif_obj = adm.get("verification") if isinstance(adm.get("verification"), dict) else {}
    pfc = verif_obj.get("package_files_checked")
    if not (isinstance(pfc, int) and not isinstance(pfc, bool)):
        pfc = None
    v["counts"]["files"] = len(files_list)
    v["counts"]["approved_paths"] = len(approved_list)
    v["counts"]["declared_approved_file_count"] = approved_file_count
    v["counts"]["declared_package_files_checked"] = pfc
    v["counts"]["actual"] = len(actual_set)
    declared = approved_file_count if approved_file_count is not None else pfc
    v["counts"]["ok"] = (len(files_list) == len(approved_list) == len(actual_set)
                         and len(file_entries) == len(files_list)
                         and (declared is None or declared == len(actual_set)))
    if not v["counts"]["ok"]:
        v["problems"].append("FILE_COUNT_MISMATCH")
    if approved_file_count is None:
        note = "回执缺顶层 approved_file_count 字段"
        if pfc is not None:
            note += "；已用 approved_paths/files/verification.package_files_checked=%d 实证核对" % pfc
        v["field_notes"].append(note)

    # 逐文件哈希/字节
    fc = v["file_checks"]
    fc["receipt_missing"] = sorted(actual_set - receipt_set)   # 主线有、回执清单缺
    fc["receipt_extra"] = sorted(receipt_set - actual_set)     # 回执有、主线缺
    for ent in file_entries:
        p = ent.get("path")
        if p not in actual_map:
            continue
        raw_b = actual_map[p]
        h = sha256_bytes(raw_b)
        fc["checked"] += 1
        ok_one = True
        if not (isinstance(ent.get("bytes"), int) and len(raw_b) == ent.get("bytes")):
            fc["bytes_mismatch"].append(p)
            ok_one = False
        post = ent.get("postimageSha256")
        if not (_is_hex64(post) and h == post.lower()):
            fc["sha_mismatch"].append(p)
            ok_one = False
        if "sourceSha256" in ent:
            src = ent.get("sourceSha256")
            if not (_is_hex64(src) and h == src.lower()):
                fc["source_mismatch"].append(p)
                ok_one = False
        if ok_one:
            fc["matched"] += 1
    fc["all_ok"] = (fc["checked"] == len(files_list) == len(actual_set) and fc["matched"] == fc["checked"]
                    and not fc["sha_mismatch"] and not fc["bytes_mismatch"] and not fc["source_mismatch"]
                    and not fc["receipt_missing"] and not fc["receipt_extra"])
    if not fc["all_ok"]:
        v["problems"].append("FILE_HASH_OR_SET_MISMATCH")

    # 对象绑定
    ob = v["object_binding"]
    if kind == "jiaoqu":
        try:
            ps = json.loads(actual_map.get(prefix + "/public-summary.json", b"{}").decode("utf-8"))
            iss = json.loads(actual_map.get(prefix + "/issue.json", b"{}").decode("utf-8"))
        except (KeyError, UnicodeDecodeError, json.JSONDecodeError):
            ps, iss = {}, {}
            ob["problems"].append("MAINLINE_PACKAGE_JSON_UNREADABLE")
        for key in ("issue_id", "event_id", "revision_root"):
            val = adm.get(key)
            if val in (None, ""):
                ob["missing"].append(key)
            elif val != ps.get(key) or val != iss.get(key):
                ob["problems"].append("IDENTITY_MISMATCH:" + key)
            else:
                ob["verified"].append(key)
        rrk = adm.get("revision_root_key")
        if rrk in (None, ""):
            ob["missing"].append("revision_root_key")
        elif rrk != iss.get("revision_root_key"):
            ob["problems"].append("IDENTITY_MISMATCH:revision_root_key")
        else:
            ob["verified"].append("revision_root_key")
        sb = adm.get("scope_boundaries")
        if not isinstance(sb, dict):
            ob["missing"].append("scope_boundaries")
        else:
            rows_obj = iss.get("rows") if isinstance(iss.get("rows"), list) else []
            scope_obj = iss.get("scope") if isinstance(iss.get("scope"), dict) else {}
            fids_actual = sorted(r.get("fid") for r in rows_obj if isinstance(r, dict) and isinstance(r.get("fid"), int))
            fids_adm = sb.get("target_fids") if isinstance(sb.get("target_fids"), list) else []
            fids_adm_clean = sorted(x for x in fids_adm if isinstance(x, int) and not isinstance(x, bool))
            field_actual = scope_obj.get("field")
            if sb.get("target_rows") == len(rows_obj) == scope_obj.get("target_count"):
                ob["verified"].append("scope_boundaries.target_rows")
            else:
                ob["problems"].append("TARGET_ROWS_MISMATCH")
            if fids_adm_clean == fids_actual and len(fids_adm) == len(fids_adm_clean):
                ob["verified"].append("scope_boundaries.target_fids")
            else:
                ob["problems"].append("TARGET_FIDS_MISMATCH")
            if sb.get("changed_field") == field_actual and isinstance(field_actual, str):
                ob["verified"].append("scope_boundaries.changed_field")
            else:
                ob["problems"].append("CHANGED_FIELD_MISMATCH")
            if sb.get("changed_columns") == ([field_actual] if isinstance(field_actual, str) else None):
                ob["verified"].append("scope_boundaries.changed_columns")
            else:
                ob["problems"].append("CHANGED_COLUMNS_MISMATCH")
            for key in ("geometry_changed", "division_codes_changed", "border_touched", "hk_macau_taiwan_touched",
                        "source_or_production_write"):
                if sb.get(key) is True:
                    ob["problems"].append("SCOPE_BOUNDARY_TRUE:" + key)
        pd = _norm_research_prefix(adm.get("package_dir"))
        if pd == prefix:
            ob["verified"].append("package_dir")
        else:
            ob["problems"].append("PACKAGE_DIR_MISMATCH")
        ob["details"] = [
            "primary identity: issue_id/event_id/revision_root(与主线 public-summary/issue 一致)",
            "scope: %s 行 / %s 字段 / fids=%s" % (
                (sb or {}).get("target_rows") if isinstance(sb, dict) else None,
                ((sb or {}).get("changed_columns") if isinstance(sb, dict) else None),
                len(((sb or {}).get("target_fids") or []) if isinstance(sb, dict) else []),
            ),
        ]
        ob["status"] = "verified" if not ob["missing"] and not ob["problems"] else ("invalid" if ob["problems"] else "insufficient")
    else:  # leshan
        try:
            man = json.loads(actual_map.get(prefix + "/MANIFEST.json", b"{}").decode("utf-8"))
            chron = json.loads(actual_map.get(prefix + "/witnesses/chronology_event_EV_1953_0024.json", b"{}").decode("utf-8"))
            patch = json.loads(actual_map.get(prefix + "/patch/patch_spec.json", b"{}").decode("utf-8"))
        except (KeyError, UnicodeDecodeError, json.JSONDecodeError):
            man, chron, patch = {}, {}, {}
            ob["problems"].append("MAINLINE_PACKAGE_JSON_UNREADABLE")
        structured = ("event_id", "package_id", "revision_root", "target_rows", "target_fids")
        present_structured = {k: adm.get(k) for k in structured if k in adm}
        for k in structured:
            if k not in adm:
                ob["missing"].append(k)
        actual_event = ((chron.get("event") or {}).get("event") or {}).get("event_id") if isinstance(chron, dict) else None
        actual_pkg = man.get("package_id") if isinstance(man, dict) else None
        if present_structured:
            if "event_id" in present_structured:
                if present_structured["event_id"] == actual_event:
                    ob["verified"].append("event_id")
                else:
                    ob["problems"].append("IDENTITY_MISMATCH:event_id")
            if "package_id" in present_structured:
                if present_structured["package_id"] == actual_pkg:
                    ob["verified"].append("package_id")
                else:
                    ob["problems"].append("IDENTITY_MISMATCH:package_id")
        # 路径前缀本身是结构化绑定
        if _norm_research_prefix(adm.get("approved_prefix")) == prefix and _norm_research_prefix(adm.get("reviewed_leaf")) == prefix:
            ob["verified"].append("reviewed_leaf/approved_prefix")
        else:
            ob["problems"].append("PREFIX_FIELDS_MISMATCH")
        # 仅作文字/实证线索，不当结构化对象绑定
        adm_text = json.dumps(adm, ensure_ascii=False)
        if actual_event and actual_event in adm_text:
            ob["indirect"].append("回执 substantive_basis 文本提及 %s（非结构化对象绑定字段）" % actual_event)
        ob["details"] = [
            "主线实际 package_id=%s；年表 EV=%s；4 行 12 字段（%d targets/%d fields）" % (
                actual_pkg, actual_event,
                len(patch.get("targets", [])) if isinstance(patch, dict) else 0,
                sum(len(t.get("fields", {})) for t in patch.get("targets", []) if isinstance(t, dict)) if isinstance(patch, dict) else 0,
            ),
        ]
        ob["status"] = "verified" if not ob["missing"] and not ob["problems"] else ("invalid" if ob["problems"] else "insufficient")

    if ob["problems"]:
        v["problems"].append("OBJECT_BINDING_MISMATCH")

    # 基线提交
    base_commit = adm.get("base_commit")
    v["base"]["base_commit"] = base_commit if isinstance(base_commit, str) and re.fullmatch(r"[0-9a-f]{7,64}", base_commit) else None
    if isinstance(base_commit, str) and re.fullmatch(r"[0-9a-f]{7,64}", base_commit) and prefix:
        bi = mainline.base_info(base_commit, prefix)
        v["base"].update({"available": bi.get("available", False), "exists": bi.get("exists"),
                          "is_ancestor": bi.get("is_ancestor"), "base_prefix_count": bi.get("base_prefix_count")})
        if bi.get("available"):
            v["base"]["ok"] = bool(bi.get("exists") and bi.get("is_ancestor") and bi.get("base_prefix_count") == 0)
            if not v["base"]["ok"]:
                v["problems"].append("BASE_COMMIT_CHECK_FAILED")
        else:
            v["field_notes"].append("目录树模式未提供 git 基线校验：未验证 base_commit 存在/祖先/基线无旧文件")
    else:
        v["problems"].append("BASE_COMMIT_MISSING_OR_INVALID")
        v["field_notes"].append("缺 base_commit 字段或格式非法")

    # 签名块
    if not any("sign" in str(k).lower() for k in adm.keys()):
        v["field_notes"].append("回执无内嵌签名字段/签名块；仅以外部固定 SHA 绑定原件（未伪造、未声称密码学验签）")

    # 状态判定
    critical_ok = (v["expected_sha_format_ok"] and v["sha_match"] and v["verdict"]["ok"]
                   and v["independence"]["ok"] and v["boundaries"]["ok"] and v["paths"]["ok"]
                   and v["counts"]["ok"] and v["file_checks"]["all_ok"]
                   and (v["base"]["ok"] is not False) and prefix is not None
                   and ob["status"] != "invalid" and "OBJECT_BINDING_MISMATCH" not in v["problems"]
                   and not any(p.startswith("BASE_COMMIT_") or p == "FILE_HASH_OR_SET_MISMATCH" for p in v["problems"]))
    if not critical_ok:
        v["state"] = "invalid"
    elif ob["status"] != "verified":
        v["state"] = "insufficient"
    else:
        v["state"] = "verified"

    if ob["status"] != "verified":
        missing_txt = "、".join(ob["missing"]) if ob["missing"] else "（无结构化字段）"
        v["field_notes"].append("缺结构化对象绑定字段：%s；仅可按回执已有路径前缀/文件清单/文字线索实证核对，未当作结构化对象绑定" % missing_txt)

    notes_txt = "；".join(v["field_notes"][:6])
    if v["state"] == "verified":
        v["detail"] = ("独立审签原件 SHA-256 与外部固定值一致；主线逐文件 %d/%d 字节+SHA-256 一致；"
                       "文件数、审批路径、对象绑定一致；仅研究包本地私有证据/补丁，非正式应用/发布/入库/生产。"
                       % (fc["matched"], len(actual_set)))
    elif v["state"] == "insufficient":
        v["detail"] = ("文件级核验通过（%d/%d 哈希+字节一致；文件数/审批路径一致），但字段不足：%s"
                       % (fc["matched"], len(actual_set), notes_txt))
    else:
        v["detail"] = "核验未通过：" + "；".join(v["problems"][:10])
    v["banner_detail"] = v["detail"] + (("；字段说明：" + notes_txt) if notes_txt and v["state"] != "insufficient" else "")
    return v


def render_admission_panel(v: dict[str, Any] | None, mainline_commit: str) -> str:
    """渲染单份 admission 核验面板；仅白名单字段，不输出绝对路径/内部审批人信息。"""
    if not v:
        return '<div class="callout callout-amber"><p>未提供该研究包的独立审签回执与外部固定 SHA；不声称已审签核验。</p></div>'
    kind_label = "jiaoqu 引用返工包" if v.get("kind") == "jiaoqu" else "leshan 乐山父码包"
    state = v.get("state")
    if state == "verified":
        badge = '<span class="badge b-ok">文件级+对象绑定已核验</span>'
        cls = "compare-ok"
    elif state == "insufficient":
        badge = '<span class="badge b-warn">文件级通过 · 字段不足</span>'
        cls = "compare-warn"
    else:
        badge = '<span class="badge b-danger">核验未通过</span>'
        cls = "compare-warn"
    fc = v["file_checks"]
    cnt = v["counts"]
    base = v["base"]
    ob = v["object_binding"]
    verdict_vals = " / ".join("%s=%s" % (esc(k), esc(val)) for k, val in v["verdict"]["values"].items()) or "缺失"
    indep = "independent=%s；issued_by_independent_reviewer=%s；author_candidate_used_as_basis=%s" % (
        "true" if "independent" in v["independence"]["checked"] else "缺/非true",
        "true" if "issued_by_independent_reviewer" in v["independence"]["checked"] else "缺/非true",
        "false" if "author_candidate_used_as_basis" in v["independence"]["checked"] else "缺/非false",
    )
    bound = "；".join("%s=%s" % (k, "true" if k == "research_only" else "false")
                      for k in ("research_only", "apply_allowed", "publish_allowed", "formal_ingestion",
                                "production_release_authorized")
                      if k in v["boundaries"]["checked"]) or "缺失"
    if v["boundaries"]["violations"]:
        bound += "；越权项：" + "、".join(esc(x) for x in v["boundaries"]["violations"])
    approved_decl = cnt["declared_approved_file_count"] if cnt["declared_approved_file_count"] is not None else "字段缺失"
    pfc_decl = cnt["declared_package_files_checked"]
    count_line = "回执 files=%d / approved_paths=%d / approved_file_count=%s%s；主线实际=%d；一致=%s" % (
        cnt["files"], cnt["approved_paths"], esc(approved_decl),
        (" / verification.package_files_checked=%d" % pfc_decl) if pfc_decl is not None else "",
        cnt["actual"], "是" if cnt["ok"] else "否")
    base_line = "base_commit=<code class=\"hash\">%s</code>；存在=%s；master 祖先=%s；基线前缀文件数=%s" % (
        esc(base["base_commit"] or "缺失"),
        "是" if base["exists"] is True else ("否" if base["exists"] is False else "未校验"),
        "是" if base["is_ancestor"] is True else ("否" if base["is_ancestor"] is False else "未校验"),
        ("%s" % base["base_prefix_count"]) if base["base_prefix_count"] is not None else "未校验")
    ob_status_zh = {"verified": "已核验", "insufficient": "字段不足", "invalid": "不一致", "missing": "缺失"}.get(ob["status"], ob["status"])
    ob_line = "对象绑定：%s" % ob_status_zh
    if ob["verified"]:
        ob_line += "；已核验字段：" + "、".join(esc(x) for x in ob["verified"][:12])
    if ob["missing"]:
        ob_line += "；缺字段：" + "、".join(esc(x) for x in ob["missing"][:12])
    notes_li = "".join("<li>%s</li>" % esc(x) for x in v["field_notes"]) or "<li>无</li>"
    probs_li = "".join("<li><code>%s</code></li>" % esc(x) for x in v["problems"][:12]) if v["problems"] else "<li>无</li>"
    details_li = "".join("<li>%s</li>" % esc(x) for x in (ob["details"] + ob["indirect"])) or "<li>无</li>"

    return (
        '<div class="compare-card %s" id="admission-%s">'
        '<h3>独立审签核验 · %s %s</h3>'
        '<dl class="kv kv-2">'
        '<div><dt>外部固定 SHA-256（给定）</dt><dd><code class="hash">%s</code></dd></div>'
        '<div><dt>原件实测 SHA-256</dt><dd><code class="hash">%s</code>（一致：<strong>%s</strong>）</dd></div>'
        '<div><dt>结论字段</dt><dd>%s</dd></div>'
        '<div><dt>独立性标记</dt><dd>%s</dd></div>'
        '<div><dt>研究边界</dt><dd>%s</dd></div>'
        '<div><dt>审批前缀</dt><dd><code>%s/</code></dd></div>'
        '<div><dt>审批路径</dt><dd>approved_paths=%d、files=%d、包外/非法路径=%d；一致=%s</dd></div>'
        '<div><dt>文件数</dt><dd>%s</dd></div>'
        '<div><dt>逐文件核对（主线 <code>%s</code>）</dt><dd>检查 %d，匹配 %d；SHA 不一致=%d、字节不一致=%d、回执缺=%d、回执多=%d</dd></div>'
        '<div><dt>基线提交</dt><dd>%s</dd></div>'
        '<div><dt>对象绑定</dt><dd>%s</dd></div>'
        '<div><dt>签名块 / 外部绑定</dt><dd>%s</dd></div>'
        '</dl>'
        '<p class="kv-line"><strong>实证说明：</strong>%s</p>'
        '<p class="kv-line"><strong>对象/主线实际事实：</strong></p><ul class="plain-list">%s</ul>'
        '<p class="kv-line"><strong>字段不足/说明：</strong></p><ul class="plain-list">%s</ul>'
        '<p class="kv-line"><strong>问题码：</strong></p><ul class="plain-list">%s</ul>'
        '</div>'
        % (
            cls, esc(v.get("kind") or "x"), esc(kind_label), badge,
            esc(v["expected_sha256"]), esc(v["actual_sha256"]), "是" if v["sha_match"] else "否",
            verdict_vals, esc(indep), esc(bound), esc(v["prefix"] or "缺失"),
            v["paths"]["approved_count"], v["paths"]["files_count"], len(v["paths"]["outside"]),
            "是" if v["paths"]["ok"] else "否", count_line, esc(mainline_commit),
            fc["checked"], fc["matched"], len(fc["sha_mismatch"]), len(fc["bytes_mismatch"]),
            len(fc["receipt_missing"]), len(fc["receipt_extra"]), base_line, esc(ob_line),
            esc(v["signature"]["note"]), esc(v["detail"]), details_li, notes_li, probs_li,
        )
    )


def indep_view(model: dict[str, Any], status: dict[str, Any] | None) -> dict[str, str]:
    """返回独立审签展示视图；无有效审签时默认缺失，绝不显示通过。"""
    if status is not None and status.get("mode") == "admission":
        st = status.get("state")
        detail = esc(status.get("banner_detail") or status.get("detail") or "")
        if st == "verified":
            head = "独立审签：已核验（研究包本地私有证据；文件级+对象绑定）"
            return {
                "state": "verified", "short": "独立审签已核验（文件级+对象绑定）", "css": "t-ok", "badge": "b-ok",
                "banner": ('<div class="ok-banner" role="note"><strong>%s。</strong>%s</div>' % (esc(head), detail)),
                "section": ('<div class="ok-banner" role="note"><p><strong>独立审签状态：已核验。</strong>%s</p>'
                            '<p>仅证明研究包本地私有证据/补丁的独立审签与主线逐文件绑定；非正式应用、发布、正式入库或生产授权；未伪造签名/回执。</p></div>'
                            % detail),
            }
        if st == "insufficient":
            head = "独立审签：文件级核验通过，但字段不足"
            return {
                "state": "insufficient", "short": "文件级通过·字段不足", "css": "t-warn", "badge": "b-warn",
                "banner": ('<div class="warn-banner" role="note"><strong>%s。</strong>%s</div>' % (esc(head), detail)),
                "section": ('<div class="warn-banner" role="note"><p><strong>独立审签状态：文件级通过，但字段不足（不显示为完整核验通过）。</strong></p><p>%s</p>'
                            '<p>缺失字段已在核验面板逐项列明；不以推断补齐，未伪造签名/回执。</p></div>' % detail),
            }
        return {
            "state": "invalid", "short": "独立审签核验未通过", "css": "t-danger", "badge": "b-danger",
            "banner": '<div class="danger-banner" role="note"><strong>独立审签：核验未通过。</strong>%s</div>' % detail,
            "section": ('<div class="danger-banner" role="note"><p><strong>独立审签状态：核验未通过（不显示为通过）。</strong></p><p>%s</p></div>' % detail),
        }
    if status is None:
        return {
            "state": "missing", "short": "缺失（未提供有效独立回执）", "css": "t-warn", "badge": "b-warn",
            "banner": '<div class="warn-banner" role="note"><strong>独立验收：缺失。</strong>未提供有效署名独立回执；'
                      '候选包自检/自评不构成独立验收。仅可按研究候选审阅，禁止正式公开。</div>',
            "section": '<div class="warn-banner" role="note"><p><strong>独立验收状态：缺失。</strong>未提供有效署名独立回执。</p>'
                       '<p>候选包内的 verification-receipt / PASS_SELF_CONTAINED 仅为工作自检（self_check / self_review_passed=false / '
                       'independent_review_signed=false），不能显示为“已独立验收”。</p></div>',
        }
    st = status.get("state")
    if st == "passed":
        return {
            "state": "passed", "short": "研究包证据独验通过（仅证据）", "css": "t-ok", "badge": "b-ok",
            "banner": '<div class="ok-banner" role="note"><strong>独立验收：研究包证据独验通过（仅研究证据）。</strong>'
                      '署名：%s · 日期：%s · 回执 SHA-256：<code class="hash">%s</code>。仅限研究包证据核验，不代表应用/发布/正式准入。</div>'
                      % (esc(status.get("signer")), esc(status.get("signed_at")), esc(status.get("receipt_sha256"))),
            "section": ('<div class="ok-banner" role="note"><p><strong>独立验收状态：研究包证据独验通过（仅证据）。</strong></p>'
                        '<dl class="kv kv-2 event-facts">'
                        '<div><dt>署名</dt><dd>%s</dd></div><div><dt>日期</dt><dd>%s</dd></div>'
                        '<div><dt>绑定核验</dt><dd>身份标记一致；绑定文件 SHA-256 已读盘重算一致</dd></div>'
                        '<div><dt>回执 SHA-256</dt><dd><code class="hash">%s</code></dd></div>'
                        '</dl><p>%s</p><p>%s</p></div>')
                       % (esc(status.get("signer")), esc(status.get("signed_at")), esc(status.get("receipt_sha256")),
                          esc(status.get("detail")), esc(status.get("scope_note"))),
        }
    if st == "failed":
        return {
            "state": "failed", "short": "署名独立回执结论：未通过", "css": "t-danger", "badge": "b-danger",
            "banner": '<div class="danger-banner" role="note"><strong>独立验收：未通过。</strong>署名独立回执结论为未通过（署名：%s）。</div>'
                      % esc(status.get("signer")),
            "section": '<div class="danger-banner" role="note"><p><strong>独立验收状态：未通过。</strong>署名独立回执结论为未通过。</p><p>%s</p></div>'
                       % esc(status.get("detail")),
        }
    # invalid / 核验不通过：绝不显示通过。
    return {
        "state": "invalid", "short": "独立回执核验未通过（不作为通过）", "css": "t-danger", "badge": "b-danger",
        "banner": '<div class="danger-banner" role="note"><strong>独立验收：未通过/回执绑定不符。</strong>%s</div>'
                  % esc(status.get("detail")),
        "section": ('<div class="danger-banner" role="note"><p><strong>独立验收状态：回执核验未通过（不显示为通过）。</strong></p>'
                    '<p>%s</p><p>原因代码：<code>%s</code>；提供者署名：%s；回执 SHA-256：<code class="hash">%s</code>。</p></div>')
                   % (esc(status.get("detail")), esc(status.get("reason")), esc(status.get("signer", "未记录")),
                      esc(status.get("receipt_sha256", ""))),
    }


def render_list(models: list[dict[str, Any]], statuses: list[dict[str, Any] | None],
                verifications: list[dict[str, Any]] | None = None, mainline_commit: str = "") -> str:
    views = [indep_view(m, st) for m, st in zip(models, statuses)]
    states = [v["state"] for v in views]
    if states and all(x in ("verified", "passed") for x in states):
        ov_short, ov_css, ov_badge = "独立审签已核验（文件级+对象绑定）", "t-ok", "b-ok"
    elif any(x in ("invalid", "failed") for x in states):
        ov_short, ov_css, ov_badge = "存在审签核验未通过", "t-danger", "b-danger"
    elif any(x == "insufficient" for x in states):
        ov_short, ov_css, ov_badge = "文件级核验通过；存在字段不足", "t-warn", "b-warn"
    elif all(x == "missing" for x in states):
        ov_short, ov_css, ov_badge = "缺失（未提供有效独立审签）", "t-warn", "b-warn"
    else:
        ov_short, ov_css, ov_badge = "部分核验（其余缺失/不足）", "t-warn", "b-warn"

    cards: list[str] = []
    for m, v in zip(models, views):
        href = "review/%s/%s/index.html" % (esc(m["event_id"]), esc(m["revision_root"]))
        if m["kind"] == "jiaoqu":
            kind_label = "研究勘误候选 · 引用返工包"
            desc = "%d 条对象 · %s · 1961 备注 ≠ 1962 广州事件" % (len(m["rows"]), esc(m["table"]))
            extra = "来源事件 <code>%s</code>（%d 年） · 修订根 <code>%s</code>" % (esc(m["event_id"]), m["event_year"], esc(m["revision_root"]))
            badges = '<span class="badge b-warn">研究候选 · 未应用</span><span class="badge b-danger">禁止发布</span><span class="badge b-neutral">非公开可检索</span><span class="badge %s">审签：%s</span>' % (v["badge"], esc(v["short"]))
        else:
            kind_label = "本地只读 · 项目编码推断"
            desc = "%d 行 %d 字段 · 项目码推断（非史实） · 无公开原文链接" % (len(m["rows"]), m["total_fields"])
            extra = "来源事件 <code>%s</code>（年表见证） · 包 <code>%s</code>" % (esc(m["event_id"]), esc(m["package_id"]))
            badges = '<span class="badge b-warn">研究推断 · 未应用</span><span class="badge b-danger">禁止正式公开</span><span class="badge b-neutral">无原文链接</span><span class="badge %s">审签：%s</span>' % (v["badge"], esc(v["short"]))
        cards.append(
            '<li><a class="event-card" href="%s">'
            '<div class="event-card-head">%s</div>'
            '<p class="event-title">%s</p>'
            '<div class="event-meta"><span>%s</span><span>%s</span></div>'
            '<div class="event-foot"><span>%s</span><span class="event-open">进入本地审阅 →</span></div>'
            '</a></li>' % (href, badges, esc(m["title"]), kind_label, desc, extra)
        )

    adm_cards = "".join(render_admission_panel(x, mainline_commit or "unknown") for x in (verifications or []))
    adm_section = ""
    if verifications:
        adm_section = (
            '<section class="panel" aria-labelledby="admission-heading">'
            '<div class="section-head"><h2 id="admission-heading">独立审签核验 · 主线研究包逐文件核对</h2>'
            '<p>只读主线 commit <code>%s</code>；原件 SHA-256 对 外部固定值；逐文件字节+SHA-256；不伪造签名/回执；不含绝对路径或审批人信息。</p></div>'
            '<div class="compare-grid">%s</div>'
            '<p class="muted">核验依据仅来自传入的原始独立审签回执、外部固定 SHA 与主线 git 研究包实际字节；'
            '不以内嵌签名块声称密码学验签，字段不足逐项列明。</p></section>'
            % (esc(mainline_commit or "unknown"), adm_cards)
        )
    body = (
        '<section class="hero"><p class="eyebrow">内部预览 · 本地回环 · 独立审签核验</p>'
        '<h1>CTAmap 研究勘误与修订本地审阅</h1>'
        '<p class="lede">本地静态审阅入口：事件列表 → 点击具体勘误/修订 → 按来源事件与修订根/包标识进入唯一深链；'
        '刷新与浏览器后退由静态路径原生支持。未提供有效审签或字段不足时不显示为完整通过。</p>'
        '<div class="status-strip">'
        '<div class="status-card"><span class="status-k">研究状态</span><strong>研究候选 · 未应用</strong></div>'
        '<div class="status-card"><span class="status-k">发布许可</span><strong class="t-danger">禁止正式公开</strong></div>'
        '<div class="status-card"><span class="status-k">独立审签</span><strong class="%s">%s</strong></div>'
        '<div class="status-card"><span class="status-k">包数量</span><strong>%d 项</strong></div>'
        '</div>'
        '<div class="danger-banner" role="note"><strong>严格区分内部预览与公开可检索：</strong>本页与详情页仅供本地回环验收，'
        '不进入公开站点、<code>web-next/public</code>、正式事件索引或搜索引擎；研究候选/推断禁止当作史实或行政沿革。</div>'
        '</section>'
        '%s'
        '<section aria-labelledby="events-heading"><div class="section-head"><h2 id="events-heading">事件/修订列表</h2>'
        '<p>点击进入唯一深链；详情页均为只读静态页。</p></div><ul class="event-list">%s</ul></section>'
        '<section class="panel" aria-labelledby="howto-heading"><h2 id="howto-heading">审阅口径</h2><ul class="plain-list">'
        '<li><strong>jiaoqu 引用返工：</strong>PUB-SRC-1 逐字原文“撤销广州市芳村、黄浦、江村3区，设立郊区”无句号、作“黄浦”；'
        'PUB-SRC-2 作“黄埔区”。两处异文逐字保留，不静默改写，不据此推定精确日期或批准程序。</li>'
        '<li><strong>leshan 乐山修订：</strong>4 行 12 字段为项目编码推断（513900→512600），无公开原文链接、'
        '未取得原件；严禁把推断当史实或正式历史代码。</li>'
        '<li><strong>独立审签核验：</strong>传入两份原始独立审签回执与外部固定 SHA，只读核对主线研究包的文件数、审批路径、'
        '对象绑定与逐文件字节/SHA-256；字段不足逐项列明；不伪造签名/回执；仅研究包本地私有证据，非正式应用/发布/入库/生产。</li>'
        '<li><strong>离线安全：</strong>页面无脚本、无外部资源；jiaoqu 仅两条真实公开 https 出处，'
        'leshan 无任何原文链接；不显示宿主机绝对路径、内部审批人信息或内部字段转储。</li>'
        '</ul></section>' % (ov_css, esc(ov_short), len(models), adm_section, "".join(cards))
    )
    foot = "审签核验生成器 v%s · 主线 %s · 内部预览 · 不进入 Git/公开索引" % (TOOL_VERSION, (mainline_commit or "unknown")[:12])
    return wrap_page("CTAmap 研究勘误与修订本地审阅（非公开可检索）", body, foot)


def render_source(src: dict[str, Any], compact: bool = False) -> str:
    cls = "row-source" if compact else "source-item"
    parts = ['<div class="%s">' % cls,
             '<div class="source-head"><span class="source-id">%s</span>'
             '<span class="source-title"><a href="%s" target="_blank" rel="noopener noreferrer nofollow">%s</a></span>'
             '<span class="badge b-info">公开出处</span></div>'
             % (esc(src["id"]), esc(src["url"]), esc(src["title"]))]
    meta = []
    if src["publisher"]:
        meta.append(esc(src["publisher"]))
    meta.append("事件年份 %d" % src["year"])
    if src["page_date"]:
        meta.append("页面日期 %s" % esc(src["page_date"]))
    parts.append('<p class="source-meta">%s</p>' % " · ".join(meta))
    parts.append('<p class="source-locator"><strong>章节/定位：</strong>%s</p>' % esc(src["chapter"]))
    parts.append('<blockquote class="quote">%s</blockquote>' % esc(src["quote"]))
    parts.append('<p class="source-url">%s</p>' % esc(src["url"]))
    if not compact:
        if src["quote_exact_note"]:
            parts.append('<p class="source-note">%s</p>' % esc(src["quote_exact_note"]))
        if src["text_variant_note"]:
            parts.append('<p class="source-note">%s</p>' % esc(src["text_variant_note"]))
        if src["access_note"]:
            parts.append('<p class="source-note">%s</p>' % esc(src["access_note"]))
    parts.append("</div>")
    return "".join(parts)


def render_jiaoqu_row(row: dict[str, Any], idx: int, total: int, sources: list[dict[str, Any]]) -> str:
    loc = row["locator"]
    delta = row.get("delta")
    p = ['<article class="row-card" id="fid-%d">' % row["fid"]]
    p.append('<header class="row-head"><span class="row-index">%02d / %02d</span>'
             '<span class="row-title">fid %d · %s · %s</span><span class="row-place">%s · %s</span>'
             '<span class="row-tags"><span class="tag">%s</span><span class="tag">第 %d 页</span><span class="tag">%s</span></span></header>'
             % (idx, total, row["fid"], esc(row["code"]), esc(row["name"]), esc(row["province"]), esc(row["prefecture"]),
                esc(loc["layer"]), loc["page"], esc(loc["cell"])))
    p.append('<div class="remark-pair">'
             '<div class="remark before"><span class="label">原备注（1961 年数据行；文本实为 1962 年广州事件，逐字保留）</span><p>%s</p></div>'
             '<div class="remark after"><span class="label">候选派生备注（研究勘误/待补资料标记；未应用）</span><p>%s</p></div>'
             '</div>' % (esc(row["before"]), esc(row["after"])))
    p.append('<div class="row-grid"><section class="mini-block"><h4>可核对公开出处 / 章节 / 引文（逐字）</h4><div class="row-source-list">')
    for src in sources:
        p.append(render_source(src, compact=True))
    p.append('</div></section>')
    p.append('<section class="mini-block"><h4>图册定位（%s）</h4><dl class="kv">' % esc(loc["layer"]))
    p.append('<div><dt>页号 / 页文件</dt><dd>第 %d 页 · <code>%s</code></dd></div>' % (loc["page"], esc(loc["page_file"])))
    p.append('<div><dt>单元格 / 行列</dt><dd><code>%s</code>（第 %d 行第 %d 列）</dd></div>' % (esc(loc["cell"]), loc["row"], loc["col"]))
    p.append('<div><dt>单元格像素矩形</dt><dd><code>[%d, %d, %d, %d]</code></dd></div>' % tuple(loc["rect"]))
    p.append('<div><dt>页面尺寸</dt><dd><code>%d × %d px</code></dd></div>' % (loc["w"], loc["h"]))
    p.append('<div><dt>页图 SHA-256</dt><dd><code class="hash">%s</code></dd></div>' % esc(loc["page_sha"]))
    p.append('<div><dt>页图像素 SHA-256</dt><dd><code class="hash">%s</code></dd></div>' % esc(loc["pixel_sha"]))
    p.append('</dl><p class="muted">定位来自候选包；仅作定位，轻量包未复制原始图册页 PNG。</p></section></div>')
    p.append('<p class="uncertainty-line"><strong>不确定性：</strong>本行所属属地非广州市；正确的本行历史备注尚未证实，'
             '当前“备注”只是研究勘误/待补史料标记，不构成替代历史事实。公开来源对 1962 年合并的具体日期/批准程序记载略有差异；'
             '候选未应用、禁止发布。</p>')
    p.append('<details class="audit-details"><summary>审阅信息：源与回滚校验引用（内部，点击展开）</summary><div class="audit-body">')
    if delta:
        p.append('<dl class="kv kv-2">'
                 '<div><dt>修订标识</dt><dd><code>%s</code></dd></div>'
                 '<div><dt>原文隔离引用</dt><dd><code>%s</code></dd></div>'
                 '<div><dt>前像摘要</dt><dd><code class="hash">%s</code></dd></div>'
                 '<div><dt>后像摘要</dt><dd><code class="hash">%s</code></dd></div>'
                 '</dl>' % (esc(delta["delta_id"]), esc(row["hist_ref"]), esc(delta["pre_digest"]), esc(delta["post_digest"])))
        p.append('<p class="kv-line"><strong>原文保留：</strong>未删除（deleted=false），原备注保留于前像、隔离历史、回滚反向编辑及 deltas 旧值。</p>')
        p.append('<p class="kv-line"><strong>回滚规则：</strong>对派生后像应用反向字段编辑恢复原备注，校验恢复后摘要等于前像摘要；不写源数据库。</p>')
        if delta["review_reasons"]:
            p.append('<p class="kv-line"><strong>审阅原因：</strong>%s</p>' % esc(" · ".join(delta["review_reasons"])))
    else:
        p.append('<p class="muted">候选包未提供 deltas.json；仅显示隔离历史引用 <code>%s</code>。</p>' % esc(row["hist_ref"]))
    p.append('</div></details></article>')
    return "".join(p)


def render_jiaoqu_detail(m: dict[str, Any], status: dict[str, Any] | None,
                         verif: dict[str, Any] | None = None, mainline_commit: str = "") -> str:
    v = indep_view(m, status)
    rows = m["rows"]
    provinces: list[str] = []
    for r in rows:
        if r["province"] not in provinces:
            provinces.append(r["province"])
    cards = "".join(render_jiaoqu_row(r, i + 1, len(rows), m["sources"]) for i, r in enumerate(rows))
    page_sources = "".join(render_source(s) for s in m["sources"])

    variant = m["variant_note"] or ""
    src_variants = [x["text_variant_note"] for x in m["sources"] if x["text_variant_note"]]
    if not variant and src_variants:
        variant = "；".join(src_variants)
    verbatim_html = ""
    if variant or m["sources"]:
        verbatim_html = ('<div class="verbatim-note"><strong>逐字引用与异文：</strong>'
                         'PUB-SRC-1 逐字原文为“撤销广州市芳村、黄浦、江村3区，设立郊区”（<strong>无句号、作“黄浦”</strong>，无土旁），'
                         '与本地年表 EV_1962_0534 描述及 15 行原备注逐字一致；PUB-SRC-2 作“<strong>黄埔区</strong>”。'
                         '两处用字差异属历史文献异文，逐字保留、不静默互相改写，不据此推定精确日期或批准程序。'
                         '（逐字自检通过：%s；自检不等于独立接收。）%s</div>'
                         % ("是" if m["verbatim_passed"] else "未记录", esc(variant)))

    pins_html = '<p class="muted">候选包未提供 source-pins.json。</p>'
    if m["pins"]:
        trs = "".join('<tr><td><code>%s</code></td><td>%s</td><td class="hash-cell">%s</td><td>%d</td><td>%s</td></tr>'
                      % (esc(p["id"]), esc(p["role_zh"]), esc(p["sha256"]), p["bytes"], esc(p["rehash_zh"])) for p in m["pins"])
        pins_html = ('<div class="table-wrap"><table class="grid"><thead><tr><th>源钉 ID</th><th>角色</th><th>SHA-256</th><th>字节</th><th>重算状态</th></tr></thead>'
                     '<tbody>%s</tbody></table></div><p class="muted">仅展示钉 ID、角色、SHA-256、字节数与重算状态；不展示宿主机路径/根挂载。</p>' % trs)

    replay_html = '<p class="muted">候选包未提供 replay-results.json。</p>'
    if m["replay"]:
        rp = m["replay"]
        replay_html = ('<ul class="plain-list">'
                       '<li>前向回放：通过=%s；行数=15；输出与声明后像一致：%s；非目标见证行未变：%s。</li>'
                       '<li>反向回滚：通过=%s；恢复结果等于前像：%s；非目标见证行未变：%s。</li>'
                       '<li>声明摘要：前像 <code class="hash">%s</code>；后像 <code class="hash">%s</code>；恢复 <code class="hash">%s</code>；'
                       '非目标见证 <code class="hash">%s</code>；恢复=前像：%s。</li></ul>'
                       '<p class="muted">均来自候选包 replay-results.json 记录；本静态页未重跑回放、未访问 GPKG/云/生产。</p>'
                       % ("是" if rp["forward_ok"] else "否", "是" if rp["forward_matches_post"] else "否",
                          "是" if rp["witness_unchanged"] else "否", "是" if rp["reverse_ok"] else "否",
                          "是" if rp["restored_exact"] else "否", "是" if rp["witness_unchanged"] else "否",
                          esc(rp["pre"] or "未记录"), esc(rp["post"] or "未记录"), esc(rp["restored"] or "未记录"),
                          esc(rp["witness"] or "未记录"), "是" if rp["restored_matches_pre"] else "否/未记录"))

    sr_html = '<p class="muted">候选包未提供 verification-receipt.json。</p>'
    if m["self_receipt"]:
        sr = m["self_receipt"]
        sr_html = ('<ul class="plain-list">'
                   '<li>verify：通过=%s；检查 %s 项，失败 %s 项。</li>'
                   '<li>单元测试：%s 项，结果 %s；回放前向/反向/恢复一致=%s/%s/%s；失败样例拒绝 %s/%s。</li>'
                   '<li>候选包自检披露：self_check_only=%s；self_signed=%s；independent_admission_requested=%s。</li>'
                   '</ul><p class="muted">以上仅为候选侧自检记录，不是独立验收；自检/自签不能显示为独验通过。%s</p>'
                   % ("是" if sr["verify_ok"] else "否", esc(sr["checks_total"]), esc(sr["checks_failed"]),
                      esc(sr["tests_ran"]), esc(sr["tests_result"] or "未记录"),
                      "是" if sr["replay_forward_ok"] else "否", "是" if sr["replay_reverse_ok"] else "否",
                      "是" if sr["restored_exact"] else "否",
                      esc(sr["failure_rejected"]), esc(sr["failure_total"]),
                      "是" if sr["self_check_only"] else "否", "是" if sr["self_signed"] else "否",
                      "是" if sr["independent_admission_requested"] else "否", esc(sr["note"])))

    hashes_html = "".join('<tr><td><code>%s</code></td><td>%d</td><td class="hash-cell">%s</td></tr>'
                          % (esc(h["name"]), h["bytes"], esc(h["sha256"])) for h in m["input_hashes"])
    hashes_html = '<div class="table-wrap"><table class="grid"><thead><tr><th>输入文件（包内相对名）</th><th>字节</th><th>SHA-256（只读计算）</th></tr></thead><tbody>%s</tbody></table></div>' % hashes_html

    body = (
        '<nav class="crumbs" aria-label="面包屑"><a class="back-link" href="../../../index.html">← 返回事件列表</a>'
        '<span class="sep" aria-hidden="true">/</span><span>%s</span><span class="sep" aria-hidden="true">/</span>'
        '<span class="mono">%s</span></nav>'
        '<section class="hero"><p class="eyebrow">内部研究预览 · 非公开可检索 · 研究候选禁止发布</p>'
        '<h1>%s</h1><p class="lede">%s</p>'
        '<p class="meta-line"><span>来源事件 <code>%s</code>（%d）</span><span>修订根 <code>%s</code></span>'
        '<span>问题编号 <code>%s</code></span></p>'
        '<div class="status-strip">'
        '<div class="status-card"><span class="status-k">研究状态</span><strong>研究候选 · 未应用</strong></div>'
        '<div class="status-card"><span class="status-k">发布许可</span><strong class="t-danger">禁止发布</strong></div>'
        '<div class="status-card"><span class="status-k">正式收录</span><strong>否 · 非正式事件索引</strong></div>'
        '<div class="status-card"><span class="status-k">独立验收</span><strong class="%s">%s</strong></div>'
        '<div class="status-card"><span class="status-k">变更范围</span><strong>仅派生副本“备注” · %d 条</strong></div></div>'
        '<div class="danger-banner" role="note"><strong>研究候选，禁止发布：</strong>本页不是正式发布、不是行政沿革认定，'
        '不进入公开站点、<code>web-next/public</code>、正式事件索引或公开可检索区。</div>%s</section>'
        '<section class="panel"><h2>1961 年备注与 1962 年广州事件的区别</h2><div class="compare-grid">'
        '<article class="compare-card"><h3>1961 年数据对象（非广州）</h3><p>%d 条 <code>%s</code> 县级记录，名称均为“%s”，'
        '分布于 %s；所属省份均非广东省广州市。</p></article>'
        '<article class="compare-card compare-warn"><h3>原备注文本 = 1962 年广州事件</h3><blockquote>“%s”</blockquote>'
        '<p>对应 1962 年来源事件 <code>%s</code>：%s<br>该 1962 年广州事件文本被误挂到上述非广州的 1961 年记录上。</p></article>'
        '<article class="compare-card compare-ok"><h3>本候选只做隔离与标记</h3><p>仅在派生属性副本中把“备注”替换为'
        '“研究勘误·尚需补充资料”标记；原文完整保存在隔离历史与回滚材料中。不改源件、几何或区划码，不声称新的历史事件，'
        '不把项目研究事件当成行政沿革。</p></article></div>'
        '<p class="note-box"><strong>非行政沿革：</strong><code>%s</code> 是研究/核对用稳定引用标识；本项目研究事件不是行政沿革决定或法定区划文件，本页候选禁止发布。</p></section>'
        '<section class="panel"><div class="section-head"><h2>来源事件与可核对公开出处</h2><p>真实公开网页外链，仅作出处、章节与引文核对；不复制全文。</p></div>'
        '<dl class="kv kv-4 event-facts"><div><dt>来源事件 ID</dt><dd><code>%s</code></dd></div>'
        '<div><dt>事件年份</dt><dd>%d 年</dd></div><div><dt>类型 / 级别</dt><dd>%s · %s</dd></div>'
        '<div><dt>事件对象</dt><dd>%s</dd></div></dl><p class="muted">%s</p><div class="source-list">%s</div>%s</section>'
        '<section aria-labelledby="rows-heading"><div class="section-head"><h2 id="rows-heading">%d 条对象逐条审阅</h2>'
        '<p>每条列出前后备注、公开出处/章节/引文、图册定位与不确定性；折叠区含源与回滚校验引用。</p></div>'
        '<div class="row-list">%s</div></section>'
        '<section class="panel"><h2>不确定性与补充资料</h2>'
        '<div class="callout callout-amber"><p><strong>公开摘要不确定性：</strong>%s</p></div>'
        '<div class="callout"><p><strong>需补充资料：</strong>%s</p></div><p class="muted">%s</p></section>'
        '<section class="panel"><h2>独立验收状态与候选包自检记录</h2>%s<div class="subpanel"><h3>候选包内自检记录（非独立验收）</h3>%s</div></section>'
        '<section class="panel"><h2>审阅参考（内部，折叠可查）</h2>'
        '<details class="page-details" id="source-pins"><summary>源钉与只读绑定（点击展开）</summary><div class="audit-body">%s</div></details>'
        '<details class="page-details" id="replay-refs"><summary>回放与回滚校验引用（来自候选包，点击展开）</summary><div class="audit-body">%s</div></details>'
        '<details class="page-details" id="input-hashes"><summary>输入文件 SHA-256（只读计算，点击展开）</summary><div class="audit-body">%s</div></details>'
        '</section>'
        % (
            esc(m["event_id"]), esc(m["revision_root"]), esc(m["title"]), esc(m["summary"]),
            esc(m["event_id"]), m["event_year"], esc(m["revision_root"]), esc(m["issue_id"]),
            v["css"], esc(v["short"]), len(rows), v["banner"],
            len(rows), esc(m["table"]), esc(rows[0]["name"]), esc("、".join(provinces)),
            esc(rows[0]["before"]), esc(m["event_id"]), esc(m["event"]["description"]),
            esc(m["event_id"]),
            esc(m["event_id"]), m["event_year"], esc(m["event"]["type"]), esc(m["event"]["level"]),
            esc(m["event"]["target"]), esc(m["citation_note"]), page_sources, verbatim_html,
            len(rows), cards,
            esc(m["public_uncertainty"]), esc(m["required_supp"]), esc(m["source_disclaimer"]),
            v["section"], sr_html, pins_html, replay_html, hashes_html,
        )
    )
    adm_html = render_admission_panel(verif, mainline_commit or "unknown") if verif is not None else ""
    if adm_html:
        adm_section = (
            '<section class="panel"><div class="section-head"><h2 id="admission-heading">独立审签核验 · 主线研究包逐文件核对</h2>'
            '<p>只读主线 commit <code>%s</code>；原件 SHA-256 对 外部固定值；逐文件字节+SHA-256；不伪造签名/回执；不含绝对路径/审批人信息。</p></div>%s</section>'
            % (esc(mainline_commit or "unknown"), adm_html)
        )
        body = body.replace('<section class="panel"><h2>1961 年备注与 1962 年广州事件的区别</h2>',
                            adm_section + '<section class="panel"><h2>1961 年备注与 1962 年广州事件的区别</h2>', 1)
    body = body.replace("独立验收状态与候选包自检记录", "独立审签核验与候选包自检记录").replace("独立验收", "独立审签")
    foot = "审签核验生成器 v%s · jiaoqu 引用返工包 · 修订根 %s · 主线 %s · 内部预览（非发布）" % (
        TOOL_VERSION, m["revision_root"], (mainline_commit or "unknown")[:12])
    return wrap_page("%s · %s · 内部审阅" % (m["title"], m["event_id"]), body, foot)


# ---------------------------------------------------------------------------
# Leshan 本地只读详情
# ---------------------------------------------------------------------------

def _leshan_chronology_html(m: dict[str, Any]) -> str:
    ch = m["chronology"]
    b, d = ch["body"], ch["dots"]
    body_block = (
        '<div class="compare-card compare-warn"><h3>%s</h3>'
        '<dl class="kv kv-2">'
        '<div><dt>数据行</dt><dd>第 %s 行（1-based）</dd></div>'
        '<div><dt>来源文件（根相对）</dt><dd><code>%s</code></dd></div>'
        '<div><dt>事件描述（逐字）</dt><dd>“%s”</dd></div>'
        '<div><dt>doc_ref（公报/文号）</dt><dd>%s</dd></div>'
        '<div><dt>正文未核标记</dt><dd><span class="badge b-warn">original_document_status=%s</span> '
        '<span class="badge b-warn">review_state=%s</span></dd></div>'
        '<div><dt>源文件 SHA-256</dt><dd><code class="hash">%s</code></dd></div>'
        '</dl><p class="muted">%s</p></div>'
        % (esc(b["label"]), esc(b["data_row"]), esc(b["relpath"]), esc(b["description"]),
           "空（未提供公报纸质/文号）" if not b["doc_ref"] else esc(b["doc_ref"]),
           esc(b["original_document_status"]), esc(b["review_state"]), esc(b["source_sha256"]),
           esc(b["note"]))
    )
    dots_block = (
        '<div class="compare-card"><h3>%s</h3>'
        '<dl class="kv kv-2">'
        '<div><dt>索引源行</dt><dd>第 %s 行</dd></div>'
        '<div><dt>事件描述（逐字）</dt><dd>“%s”</dd></div>'
        '<div><dt>索引行未核标记</dt><dd><span class="badge b-warn">original_document_status=%s</span> '
        '<span class="badge b-warn">review_state=%s</span></dd></div>'
        '<div><dt>生效 / 实施日期</dt><dd>%s / %s</dd></div>'
        '<div><dt>快照套用</dt><dd>%s</dd></div>'
        '<div><dt>索引文件（根相对）</dt><dd><code>%s</code></dd></div>'
        '<div><dt>索引文件 SHA-256</dt><dd><code class="hash">%s</code></dd></div>'
        '<div><dt>索引行 source_sha256</dt><dd><code class="hash">%s</code></dd></div>'
        '</dl><p class="muted">dots 为原始事件索引（派生索引层），与年表正文分列；两层各自标注未核，不合并成单一结论。</p></div>'
        % (esc(d["label"]), esc(d["index_source_row"]), esc(d["description"]),
           esc(d["original_document_status"]), esc(d["review_state"]),
           "空" if not d["effective_date"] else esc(d["effective_date"]),
           "空" if not d["implementation_date"] else esc(d["implementation_date"]),
           "空" if not d["snapshot_applied"] else esc(d["snapshot_applied"]),
           esc(d.get("file_relpath") or "未记录"), esc(d.get("file_sha256") or "未记录"),
           esc(d["source_sha256"]))
    )
    note = '<p class="muted">%s</p>' % esc(ch["witness_note"]) if ch["witness_note"] else ""
    return ('<div class="section-head"><h2>原始依据：年表正文与 dots 索引（两层未核标记分列）</h2>'
            '<p>无公开网址/公报文号；不编造引用。</p></div>'
            '<div class="compare-grid">%s%s</div>%s' % (body_block, dots_block, note))


def _leshan_qa_html(m: dict[str, Any]) -> str:
    qas = m["qa_attribution"]
    if not qas:
        return '<p class="muted">名录节选未提供眉山县 1954/1955 的 QA 标注归因。</p>'
    items: list[str] = []
    for q in qas:
        items.append(
            '<li><strong>%d 年 %s</strong>（县级码 %s；地级码 %s）：QA 标注“%s”来自<strong>增强名录</strong> '
            '<code>%s</code>（<code>_qa_pin_id</code>，根相对 <code>%s</code>）；'
            '普通原名录 <code>%s</code>（<code>_source_pin_id</code>，<code>%s</code>）<strong>不含 <code>_qa_issues</code> 标注列</strong>，'
            '仅作名录数据，不能把该 QA 注释归给普通原名录。</li>'
            % (q["year"], esc(q["name"]), esc(q["county_code"]), esc(q["parent_code"]),
               esc(q["qa_issues"]), esc(q["qa_pin_id"]), esc(q["enhanced_relpath"]),
               esc(q["source_pin_id"]), esc(q["ordinary_relpath"]))
        )
    return ('<div class="callout callout-amber"><p><strong>QA 标注来源纠正：</strong>“父码前4位断裂”是增强名录的 QA 标注，'
            '来源为 <code>roster_with_issues_1954</code> / <code>roster_with_issues_1955</code>（<code>_qa_pin_id</code>）；'
            '不是不含 <code>_qa_issues</code> 列的普通原名录 <code>roster_1954</code> / <code>roster_1955</code>。</p></div>'
            '<ul class="plain-list">%s</ul>' % "".join(items))


def _leshan_rows_html(m: dict[str, Any]) -> str:
    parts = ['<p class="muted">共 <strong>%d 行 / %d 个字段</strong>；点击各行展开前后对照。全部为项目编码推断（513900→512600），非正式历史代码。</p>'
             % (len(m["rows"]), m["total_fields"])]
    for i, r in enumerate(m["rows"]):
        parts.append('<details class="field-details" id="target-%d">' % (i + 1))
        parts.append('<summary>%02d · %d %s · <code>%s</code> fid %d %s · %d 字段</summary>'
                     % (i + 1, r["year"], esc(r["level"]), esc(r["table"]), r["fid"], esc(r["name"]), len(r["fields"])))
        parts.append('<div class="audit-body"><dl class="kv kv-2">'
                     '<div><dt>目标键</dt><dd><code>%s</code></dd></div>'
                     '<div><dt>操作</dt><dd>%s</dd></div>'
                     '<div><dt>根因角色</dt><dd>%s</dd></div>'
                     '<div><dt>关联台账项</dt><dd>%s 项</dd></div></dl>'
                     % (esc(r["key"]), esc(r["operation"] or "UPDATE_ATTRIBUTES"), esc(r["root_cause_role"] or "未记录"),
                        len(r["issue_refs"])))
        parts.append('<div class="table-wrap"><table class="grid"><thead><tr><th>字段</th><th>前值</th><th>推断后值</th></tr></thead><tbody>')
        for f in r["fields"]:
            parts.append('<tr><td><code>%s</code></td><td><code>%s</code></td><td><code>%s</code></td></tr>'
                         % (esc(f["field"]), esc(f["before"]), esc(f["after"])))
        parts.append('</tbody></table></div>')
        if r["rationale"]:
            parts.append('<p class="kv-line"><strong>推断依据：</strong>%s</p>' % esc(r["rationale"]))
        parts.append('</div></details>')
    return "".join(parts)


def _leshan_images_html(m: dict[str, Any]) -> str:
    imgs = m["images"]
    if not imgs:
        return '<p class="muted">候选包未提供图定位。</p>'
    parts = ['<p class="muted">仅作显示上下文定位：未复制 PNG，仅根相对定位 + 主线 SHA；图为全国总览，不能证明父码值，也不是修正依据。</p>']
    for im in imgs:
        dims = " × ".join(str(x) for x in im["dimensions"] if x) if im["dimensions"] else "未记录"
        parts.append('<div class="source-item"><div class="source-head"><span class="source-id">%s</span>'
                     '<span class="source-title">%s 年 %s 图</span><span class="badge b-neutral">仅定位，未复制</span></div>'
                     '<dl class="kv kv-2"><div><dt>根相对路径</dt><dd><code>%s</code></dd></div>'
                     '<div><dt>尺寸</dt><dd>%s</dd></div>'
                     '<div><dt>主线 SHA-256</dt><dd><code class="hash">%s</code></dd></div>'
                     '<div><dt>包内副本</dt><dd>%s</dd></div></dl>'
                     '<p class="source-locator"><strong>可见观察：</strong>%s</p>'
                     '<p class="source-note"><strong>局限：</strong>%s</p></div>'
                     % (esc(im["id"]), esc(im["year"]), esc(im["level"]), esc(im["relpath"]), esc(dims),
                        esc(im["mainline_sha256"]), "有" if im["copy_in_package"] else "无（未复制）",
                        esc(im["observed"]), esc(im["limitations"])))
    return '<div class="source-list">%s</div>' % "".join(parts)


def _leshan_rollback_html(m: dict[str, Any]) -> str:
    rb = m["rollback"]
    non_target_same = bool(rb["non_target_sha_before"] and rb["non_target_sha_before"] == rb["non_target_sha_after"])
    restored_same = bool(rb["rollback_restores_before_sha256"]
                         and rb["rollback_restores_before_sha256"] == rb["before_file_sha256"])
    return ('<dl class="kv kv-2">'
            '<div><dt>样本行数 / 非目标行</dt><dd>%s 行 / %s 行</dd></div>'
            '<div><dt>目标键</dt><dd>%s</dd></div>'
            '<div><dt>前向 / 反向操作</dt><dd>%d / %d 条</dd></div>'
            '<div><dt>源 GPKG 修改</dt><dd>否（geometry_changed=%s）</dd></div>'
            '<div><dt>前像文件 SHA-256</dt><dd><code class="hash">%s</code></dd></div>'
            '<div><dt>后像文件 SHA-256</dt><dd><code class="hash">%s</code></dd></div>'
            '<div><dt>回滚恢复后 SHA-256</dt><dd><code class="hash">%s</code></dd></div>'
            '<div><dt>回滚恢复=前像</dt><dd>%s</dd></div>'
            '<div><dt>非目标规范摘要（前/后）</dt><dd>保持=%s</dd></div>'
            '<div><dt>可回滚声明</dt><dd>%s</dd></div>'
            '</dl>'
            '<p class="muted">回滚见证来自 patch/patch_spec.json 的 reverse 操作与 witnesses/expected_state.json；'
            '仅为派生属性样本回放，不改源 GPKG/几何。</p>'
            % (esc(rb["row_count"]), esc(rb["non_target_row_count"]), esc("、".join(rb["target_keys"])),
               rb["forward_ops"], rb["reverse_ops"], "是" if rb["geometry_changed"] else "否",
               esc(rb["before_file_sha256"]), esc(rb["after_file_sha256"]), esc(rb["rollback_restores_before_sha256"]),
               "是" if restored_same else "否/未记录", "是" if non_target_same else "否/未记录",
               "是" if rb["rollbackable"] else "否"))


def _leshan_sources_html(m: dict[str, Any]) -> str:
    if not m["pins"]:
        return '<p class="muted">候选包未提供 sources.json 源钉。</p>'
    trs = []
    for p in m["pins"]:
        trs.append('<tr><td><code>%s</code></td><td>%s</td><td><code>%s</code></td><td><code>%s</code></td>'
                   '<td class="hash-cell">%s</td><td>%d</td></tr>'
                   % (esc(p["id"]), esc(p["role_zh"]), esc(p["root_param"]), esc(p["relpath"]),
                      esc(p["sha256"]), p["bytes"]))
    return ('<div class="table-wrap"><table class="grid"><thead><tr><th>源钉 ID</th><th>角色</th><th>运行时根参数</th>'
            '<th>根相对路径</th><th>SHA-256</th><th>字节</th></tr></thead><tbody>%s</tbody></table></div>'
            '<p class="muted">仅显示逻辑根参数名与根相对路径（无盘符/无宿主机绝对路径）；所有外部根均由运行参数提供。</p>'
            % "".join(trs))


def render_leshan_detail(m: dict[str, Any], status: dict[str, Any] | None,
                         verif: dict[str, Any] | None = None, mainline_commit: str = "") -> str:
    v = indep_view(m, status)
    ch = m["chronology"]["body"]
    rows_html = _leshan_rows_html(m)
    img_html = _leshan_images_html(m)
    rb_html = _leshan_rollback_html(m)
    src_html = _leshan_sources_html(m)
    qa_html = _leshan_qa_html(m)
    chron_html = _leshan_chronology_html(m)

    unc_items = "".join('<li><strong>%s %s：</strong>%s<br><span class="muted">影响：%s 下一步：%s</span></li>'
                        % (esc(u["id"]), esc(u["topic"]), esc(u["statement"]), esc(u["impact"]), esc(u["next"]))
                        for u in m["uncertainties"])
    if not unc_items:
        unc_items = '<li>候选包未列出不确定性条目。</li>'
    blocked = "、".join(esc(x) for x in m["blocked_actions"]) or "未记录"
    req_before = "".join('<li>%s</li>' % esc(x) for x in m["required_before_apply"]) or '<li>未记录</li>'

    self_html = '<p class="muted">候选包未提供自检回执。</p>'
    if m["self_receipt"]:
        sr = m["self_receipt"]
        self_html = ('<ul class="plain-list">'
                     '<li>自检状态：<code>%s</code>；检查 %s 项通过 %s 项，失败 %s 项。</li>'
                     '<li>independent_review_signed=%s；self_review_passed=%s。</li></ul>'
                     '<p class="muted">%s</p>'
                     % (esc(sr["status"]), esc(sr["checks_total"]), esc(sr["checks_passed"]), esc(sr["checks_failed"]),
                        "是" if sr["independent_review_signed"] else "否",
                        "是" if sr["self_review_passed"] else "否", esc(sr["note"])))

    hashes_html = "".join('<tr><td><code>%s</code></td><td>%d</td><td class="hash-cell">%s</td></tr>'
                          % (esc(h["name"]), h["bytes"], esc(h["sha256"])) for h in m["input_hashes"])

    body = (
        '<nav class="crumbs" aria-label="面包屑"><a class="back-link" href="../../../index.html">← 返回事件列表</a>'
        '<span class="sep" aria-hidden="true">/</span><span>%s</span><span class="sep" aria-hidden="true">/</span>'
        '<span class="mono">%s</span></nav>'
        '<section class="hero"><p class="eyebrow">本地只读 · 项目编码推断 · 无公开原文链接 · 禁止正式公开</p>'
        '<h1>%s</h1><p class="lede">%s</p>'
        '<p class="meta-line"><span>来源事件（年表见证） <code>%s</code></span><span>候选包 <code>%s</code></span>'
        '<span>包状态 <code>%s</code></span></p>'
        '<div class="status-strip">'
        '<div class="status-card"><span class="status-k">性质</span><strong>项目编码推断 · 研究候选</strong></div>'
        '<div class="status-card"><span class="status-k">正式历史代码</span><strong class="t-danger">否 · 不得当史实</strong></div>'
        '<div class="status-card"><span class="status-k">发布许可</span><strong class="t-danger">禁止正式公开</strong></div>'
        '<div class="status-card"><span class="status-k">公开原文链接</span><strong>无（不编造引用）</strong></div>'
        '<div class="status-card"><span class="status-k">独立验收</span><strong class="%s">%s</strong></div></div>'
        '<div class="danger-banner" role="note"><strong>严禁把推断当史实：</strong>本页 513900→512600 仅为项目编码推断，'
        '不是正式历史代码、不是行政沿革、不是法定区划结论；未取得 1954/1955 公报/简册原件，无公开原文链接，禁止正式公开或据此宣称官方确认。</div>'
        '%s</section>'
        '<section class="panel"><h2>推断声明与依据</h2><div class="compare-grid">'
        '<article class="compare-card compare-warn"><h3>仅项目编码推断</h3><p>%s</p></article>'
        '<article class="compare-card"><h3>编码惯例（内部一致性）</h3><p>%s</p></article>'
        '<article class="compare-card"><h3>缺陷定位</h3><p>%s</p></article></div>'
        '<p class="note-box"><strong>无原文链接：</strong>未取得公开网址、公报文号或原件；仅提供本地年表/名录见证与根相对定位哈希，不编造引用。'
        '%s</p></section>'
        '<section class="panel">%s</section>'
        '<section class="panel"><h2>QA 标注与原名录/增强名录归因</h2>%s</section>'
        '<section aria-labelledby="rows-heading"><div class="section-head"><h2 id="rows-heading">4 行 12 字段（点击查看前后对照）</h2>'
        '<p>两专区行各 4 字段、两眉山县行各 2 字段，共 12 个字段变更；推断值不得当史实。</p></div>%s</section>'
        '<section class="panel"><h2>图定位与回滚见证</h2>'
        '<details class="page-details" id="images"><summary>图定位（%d 幅，仅定位+SHA，未复制 PNG；点击展开）</summary><div class="audit-body">%s</div></details>'
        '<details class="page-details" id="rollback"><summary>回滚见证（正向/反向补丁、预期摘要；点击展开）</summary><div class="audit-body">%s</div></details>'
        '</section>'
        '<section class="panel"><h2>不确定性与复核门禁</h2><ul class="plain-list">%s</ul>'
        '<div class="callout"><p><strong>禁止动作：</strong>%s</p></div>'
        '<div class="callout"><p><strong>任何应用前必须：</strong></p><ul class="plain-list">%s</ul></div>'
        '<p class="muted">review_required=true；independent_review_required=true；apply_allowed=false；publish_allowed=false。</p></section>'
        '<section class="panel"><h2>独立验收状态与候选包自检记录</h2>%s<div class="subpanel"><h3>候选包内自检（非独立验收）</h3>%s</div></section>'
        '<section class="panel"><h2>审阅参考（内部，折叠可查）</h2>'
        '<details class="page-details" id="source-pins"><summary>源钉与根相对定位（无盘符；点击展开）</summary><div class="audit-body">%s</div></details>'
        '<details class="page-details" id="input-hashes"><summary>输入文件 SHA-256（只读计算，点击展开）</summary><div class="audit-body">'
        '<div class="table-wrap"><table class="grid"><thead><tr><th>输入文件（包内相对名）</th><th>字节</th><th>SHA-256</th></tr></thead><tbody>%s</tbody></table></div>'
        '<p class="muted">候选包 MANIFEST：payload_set_sha256 <code class="hash">%s</code>；文件数 %s；完整性：%s。</p></div></details>'
        '</section>'
        % (
            esc(m["event_id"]), esc(m["package_id"]), esc(m["title"]), esc(m["summary"]),
            esc(m["event_id"]), esc(m["package_id"]), esc(m["status"]),
            v["css"], esc(v["short"]), v["banner"],
            esc(m["confidence"]), esc(m["coding_convention"]), esc(m["defect_localization"]),
            esc(m["sources_note"]), chron_html, qa_html, rows_html,
            len(m["images"]), img_html, rb_html,
            unc_items, blocked, req_before, v["section"], self_html, src_html, hashes_html,
            esc(m["payload_set_sha256"]), esc(m["file_count"]), esc(m["integrity"]),
        )
    )
    adm_html = render_admission_panel(verif, mainline_commit or "unknown") if verif is not None else ""
    if adm_html:
        adm_section = (
            '<section class="panel"><div class="section-head"><h2 id="admission-heading">独立审签核验 · 主线研究包逐文件核对</h2>'
            '<p>只读主线 commit <code>%s</code>；原件 SHA-256 对 外部固定值；逐文件字节+SHA-256；不伪造签名/回执；不含绝对路径/审批人信息。</p></div>%s</section>'
            % (esc(mainline_commit or "unknown"), adm_html)
        )
        body = body.replace('<section class="panel"><h2>推断声明与依据</h2>',
                            adm_section + '<section class="panel"><h2>推断声明与依据</h2>', 1)
    body = body.replace("独立验收状态与候选包自检记录", "独立审签核验与候选包自检记录").replace("独立验收", "独立审签")
    foot = "审签核验生成器 v%s · leshan 本地只读 · 项目码推断（非史实）· 无原文链接 · 主线 %s · 内部预览" % (
        TOOL_VERSION, (mainline_commit or "unknown")[:12])
    return wrap_page("%s · %s · 本地只读审阅" % (m["title"], m["event_id"]), body, foot)


def _parse_admission_pin(spec: str) -> tuple[Path, str]:
    if "=" not in spec:
        raise InputError("--admission-pin 需为 <原始回执路径>=<外部固定SHA256>")
    path_s, sha = spec.rsplit("=", 1)
    if not path_s.strip():
        raise InputError("--admission-pin 缺少回执路径")
    return Path(path_s.strip()), sha.strip()


def _validate_verified_out(out_dir: Path, mainline: Any) -> Path:
    out = Path(out_dir).expanduser().resolve()
    parts = {p.lower() for p in out.parts}
    if "public" in parts or ".git" in parts:
        raise OutputPathError("输出目录不得位于 public/ 或 .git/ 内")
    if out == out.parent or out == Path(out.anchor):
        raise OutputPathError("输出目录不能是磁盘根")
    if isinstance(mainline, GitMainline):
        md = Path(mainline.git_dir)
        if out == md or within(out, md) or within(md, out):
            raise OutputPathError("输出目录不得与主线 git 仓库互相包含")
    if isinstance(mainline, TreeMainline):
        root = mainline.root
        if out == root or within(out, root) or within(root, out):
            raise OutputPathError("输出目录不得与主线目录树互相包含")
    if out.exists() and not out.is_dir():
        raise OutputPathError("输出路径已存在且不是目录")
    return out


def _verif_summary(v: dict[str, Any]) -> dict[str, Any]:
    return {
        "kind": v.get("kind"),
        "state": v.get("state"),
        "expected_sha256": v.get("expected_sha256"),
        "actual_sha256": v.get("actual_sha256"),
        "sha_match": v.get("sha_match"),
        "prefix": v.get("prefix"),
        "files": v["counts"]["files"],
        "approved_paths": v["counts"]["approved_paths"],
        "declared_approved_file_count": v["counts"]["declared_approved_file_count"],
        "declared_package_files_checked": v["counts"]["declared_package_files_checked"],
        "actual_files": v["counts"]["actual"],
        "counts_ok": v["counts"]["ok"],
        "paths_ok": v["paths"]["ok"],
        "checked": v["file_checks"]["checked"],
        "matched": v["file_checks"]["matched"],
        "files_all_ok": v["file_checks"]["all_ok"],
        "objects_verified": v["object_binding"]["verified"],
        "objects_missing": v["object_binding"]["missing"],
        "object_binding_status": v["object_binding"]["status"],
        "base": {k: v["base"][k] for k in ("base_commit", "available", "exists", "is_ancestor", "base_prefix_count", "ok")},
        "field_notes": v["field_notes"],
        "problems": v["problems"],
        "mainline_commit": v.get("mainline_commit"),
    }


def generate_verified(admission_pins: list[tuple[Path, str]], out_dir: Path, mainline: Any) -> dict[str, Any]:
    if not admission_pins:
        raise InputError("至少需要一份 --admission-pin（原始回执 + 外部固定 SHA256）")
    out = _validate_verified_out(Path(out_dir), mainline)

    verifs: list[dict[str, Any]] = []
    by_kind: dict[str, dict[str, Any]] = {}
    for ap, exp in admission_pins:
        v = verify_admission(ap, exp, mainline)
        verifs.append(v)
        k = v.get("kind")
        if k in ("jiaoqu", "leshan"):
            if k in by_kind:
                raise InputError("同一研究包收到多份独立审签回执，拒绝猜测选择")
            by_kind[k] = v
    ordered_verifs = sorted(verifs, key=lambda x: {"jiaoqu": 0, "leshan": 1}.get(x.get("kind"), 9))

    models: list[dict[str, Any]] = []
    statuses: list[dict[str, Any] | None] = []
    model_verifs: list[dict[str, Any]] = []
    for kind in ("jiaoqu", "leshan"):
        if kind not in by_kind:
            continue
        v = by_kind[kind]
        prefix = v.get("prefix")
        if not prefix:
            continue
        full = mainline.read_package(prefix)
        rel = {}
        for fp, raw in full.items():
            if fp.startswith(prefix + "/"):
                rel[fp[len(prefix) + 1:]] = raw
        if not rel:
            raise InputError("主线未找到研究包文件：%s/" % prefix)
        model = detect_and_load(BlobPath(rel))
        if model["kind"] != kind:
            raise IntegrityError("主线包类型与独立审签回执对象不一致：%s" % kind)
        models.append(model)
        statuses.append({"mode": "admission", "state": v["state"], "detail": v["detail"],
                         "banner_detail": v["banner_detail"]})
        model_verifs.append(v)

    pages: dict[Path, str] = {}
    list_html = render_list(models, statuses, ordered_verifs, mainline.commit)
    assert_safe_output(list_html, "列表页")
    pages[out / "index.html"] = list_html
    pages[out / "robots.txt"] = "User-agent: *\nDisallow: /\n"
    for m, st, v in zip(models, statuses, model_verifs):
        if m["kind"] == "leshan":
            detail = render_leshan_detail(m, st, v, mainline.commit)
        else:
            detail = render_jiaoqu_detail(m, st, v, mainline.commit)
        assert_safe_output(detail, "详情页 " + m["event_id"])
        rel_page = Path("review") / m["event_id"] / m["revision_root"] / "index.html"
        pages[out / rel_page] = detail

    out.mkdir(parents=True, exist_ok=True)
    for path, content in pages.items():
        if not within(path, out):
            raise OutputPathError("输出路径越界")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)

    return {
        "ok": True,
        "out_dir": str(out_dir),
        "mainline_commit": mainline.commit,
        "mainline_engine": "git" if isinstance(mainline, GitMainline) else "tree",
        "admissions": [_verif_summary(v) for v in ordered_verifs],
        "packages": [
            {
                "kind": m["kind"], "event_id": m["event_id"], "revision_root": m["revision_root"],
                "rows": len(m["rows"]), "fields": m.get("total_fields", len(m["rows"])),
                "state": st["state"], "page": "review/%s/%s/index.html" % (m["event_id"], m["revision_root"]),
                "integrity": m.get("integrity"),
            }
            for m, st in zip(models, statuses)
        ],
        "files": ["index.html", "robots.txt"] + [
            "review/%s/%s/index.html" % (m["event_id"], m["revision_root"]) for m in models
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="CTAmap 研究勘误/修订 → 独立审签核验 + 主线逐文件核对 本地静态审阅页（只读；不写 Git/公开/源件/云/GIS）",
        epilog=(
            "传入 --admission-pin <原始回执>=<外部固定SHA256>（可多份）；"
            "只读核对主线研究包（--mainline-git-dir + --mainline-ref，或 --mainline-tree）；"
            "不够字段逐项列明；不伪造签名/回执；仅研究包本地私有证据，禁止正式公开。"
        ),
    )
    parser.add_argument("--mainline-git-dir", default=None, help="主线 git 仓库目录（只读 rev-parse/ls-tree/cat-file/merge-base）")
    parser.add_argument("--mainline-tree", default=None, help="主线目录树根（含 research/；离线/测试用）")
    parser.add_argument("--mainline-ref", default="master", help="主线 ref（默认 master）")
    parser.add_argument("--mainline-label", default="tree-unpinned", help="--mainline-tree 模式显示的版本标签")
    parser.add_argument("--admission-pin", action="append", default=[], help="原始回执=外部固定 SHA256（可重复）")
    parser.add_argument("--admission", action="append", default=[], help="原始回执路径（与 --admission-sha256 按序配对）")
    parser.add_argument("--admission-sha256", action="append", default=[], help="外部固定 SHA256（与 --admission 按序配对）")
    parser.add_argument("--out-dir", default="demo", help="静态输出目录（默认 ./demo）")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出核验摘要")
    args = parser.parse_args(argv)

    try:
        if bool(args.mainline_git_dir) == bool(args.mainline_tree):
            raise InputError("需且仅需 --mainline-git-dir 或 --mainline-tree 之一")
        pins: list[tuple[Path, str]] = [_parse_admission_pin(x) for x in args.admission_pin]
        if args.admission or args.admission_sha256:
            if len(args.admission) != len(args.admission_sha256):
                raise InputError("--admission 与 --admission-sha256 数量必须一致")
            pins += [(Path(p), s) for p, s in zip(args.admission, args.admission_sha256)]
        if not pins:
            raise InputError("至少需要一份 --admission-pin 或 --admission/--admission-sha256")
        if args.mainline_git_dir:
            mainline: Any = GitMainline(args.mainline_git_dir, args.mainline_ref)
        else:
            mainline = TreeMainline(args.mainline_tree, args.mainline_label)
        result = generate_verified(pins, Path(args.out_dir), mainline)
    except GenError as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            print("生成失败：%s" % exc, file=sys.stderr)
        return 2

    zh = {"verified": "已核验（文件级+对象绑定）", "insufficient": "文件级通过·字段不足",
          "invalid": "核验未通过", "missing": "缺失"}
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print("已生成审签核验静态页（仅内部预览；未写 GitHub/公开站/源件/云/GIS/生产）：")
        print("  列表：%s" % (Path(result["out_dir"]) / "index.html").as_posix())
        print("  主线：%s（%s）" % (result["mainline_commit"], result["mainline_engine"]))
        for a in result["admissions"]:
            print("  [%s] 审签=%s；原件SHA一致=%s；文件 %s/%s（主线 %s）；对象绑定=%s；缺字段=%s" % (
                a["kind"], zh.get(a["state"], a["state"]), "是" if a["sha_match"] else "否",
                a["matched"], a["checked"], a["actual_files"], a["object_binding_status"],
                "、".join(a["objects_missing"]) or "无"))
        for pkg in result["packages"]:
            print("  详情：%s（%d 行；审签=%s）" % (
                (Path(result["out_dir"]) / pkg["page"]).as_posix(), pkg["rows"], zh.get(pkg["state"], pkg["state"])))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
