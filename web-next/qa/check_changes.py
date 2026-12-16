#!/usr/bin/env python3
"""Low-load consistency check for the public change index.

The index at ``public/changes/index.json`` is an array.  Every item must use
exactly these fields::

    id, year, title, type, province, name, code, level, source,
    beforeName, beforeCode, afterName, afterCode, before, after

``before`` and ``after`` are either null or a public search record with the
fields ``featureId, code, name, level, provinceCode, provinceName, year, kind``.
By construction ``before`` belongs to ``year - 1`` and ``after`` to ``year``.

For every side this script independently:

* re-runs the conservative name/code/level/province identity lookup against
  ``packages/YYYY/search.json`` and records no-match / multiple-match instead
  of choosing a first hit;
* verifies the linked object against that exact search record;
* opens only the linked feature's map shard
  (``features/province/all.json`` or ``features/{level}/{provinceCode}.json``)
  and verifies a unique feature with the same public properties.

Search files and map shards are read lazily, one referenced year or shard at a
time, behind a small bounded cache.  Unrelated years and shards are never
scanned.  Private absolute paths and sensitive field names/values are rejected;
diagnostics never echo the rejected value.

Run:
  python -B qa/check_changes.py
  python -B qa/check_changes.py --index <path> --packages <dir> --json

Unbound sides with no unique match are counted separately. An unbound side
with a unique search match but a missing map shard/feature is a missing-map
clue, not a verified link. Unique matches with a present map are reported as
stale bindings; cross-province and paired multi-code contradictions are
reported only when the search data provides an unambiguous witness. Province
predecessors are matched against their own names and codes in the prior year.

Exit codes: 0 no findings (unbound clues may remain), 1 findings, 2 setup blocked.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
from collections import Counter, OrderedDict, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_INDEX = PROJECT_ROOT / "public" / "changes" / "index.json"
DEFAULT_PACKAGES = PROJECT_ROOT / "runtime" / "cloud-release" / "packages"

ITEM_FIELDS = (
    "id",
    "year",
    "title",
    "type",
    "province",
    "name",
    "code",
    "level",
    "source",
    "beforeName",
    "beforeCode",
    "afterName",
    "afterCode",
    "before",
    "after",
)
LINK_FIELDS = (
    "featureId",
    "code",
    "name",
    "level",
    "provinceCode",
    "provinceName",
    "year",
    "kind",
)
LEVELS = frozenset(("province", "prefecture", "county"))
SIDES = ("before", "after")
SIDE_IDENTITY = {
    "before": ("beforeName", "beforeCode"),
    "after": ("afterName", "afterCode"),
}

MAX_INDEX_BYTES = 64 * 1024 * 1024
MAX_PACKAGE_BYTES = 64 * 1024 * 1024
MAX_STRING = 4096
SEARCH_CACHE_LIMIT = 4
SHARD_CACHE_LIMIT = 16
DEFAULT_MAX_DETAILS = 20

ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
CODE_RE = re.compile(r"^[0-9]{6}$")
ITEM_CODE_RE = re.compile(r"^[0-9]{6}(?:\s*[；;,，、/]\s*[0-9]{6})*$")
FEATURE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
YEAR_MIN = 1949
YEAR_MAX = 2026

PRIVATE_PATH_RES = (
    # Windows drive paths, including forward-slash spellings.
    re.compile(r"(?i)(?<![A-Za-z0-9])[A-Za-z]:[\\/]{1,2}(?:[^\s\"'<>|]+)"),
    # UNC shares.
    re.compile(r"\\\\[^\\\s\"'<>|]+\\[^\\\s\"'<>|]+"),
    re.compile(r"(?i)\bfile:/{1,}"),
    # Common private home/system prefixes.
    re.compile(r"(?i)(?<![A-Za-z0-9])/(?:home|users|root|mnt|media|private|tmp)/[^/\s\"'<>]+"),
    re.compile(r"(?<![A-Za-z0-9])~[\\/]"),
    # Local-only network endpoints.
    re.compile(
        r"(?i)\b(?:localhost|127(?:\.\d{1,3}){3}|0\.0\.0\.0|10(?:\.\d{1,3}){3}"
        r"|192\.168(?:\.\d{1,3}){2}|172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2})\b"
    ),
)
PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY-----"
)
SECRET_VALUE_RE = re.compile(
    r"(?i)(?:[\"']?(?:password|passwd|pwd|api[_-]?key|access[_-]?token|"
    r"client[_-]?secret|secret[_-]?key|authorization|cookie)[\"']?)"
    r"\s*[:=]\s*[\"']?([^\s\"'&,;]{6,})"
)
SECRET_QUERY_RE = re.compile(
    r"(?i)[?&](?:password|passwd|token|access[_-]?token|api[_-]?key|secret|"
    r"client[_-]?secret)="
)
TOKEN_RE = re.compile(
    r"(?i)(?:AKIA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|xox[baprs]-[A-Za-z0-9-]{10,}|sk-[A-Za-z0-9]{20,}"
    r"|cf_(?:api|token)[A-Za-z0-9_-]{10,})"
)
SENSITIVE_KEY_RE = re.compile(
    r"(?i)(?:^|[._-])(?:credentials?|secrets?|passwords?|passwd|pwd|"
    r"api[_-]?key|access[_-]?token|token|authorization|cookie|session|"
    r"private[_-]?key|local[_-]?path|file[_-]?path|path|dir(?:ectory)?|"
    r"owner|user(?:name)?|email|phone|ip(?:address)?|proposal|proposals|"
    r"提案|议案)(?:$|[._-])"
)
PLACEHOLDER_RE = re.compile(
    r"(?i)^(?:your[-_ ]|example|dummy|placeholder|changeme|replace|"
    r"test[-_ ]|<|\$\{|\*+|x{4,}|redacted|none|null)"
)


class SetupError(Exception):
    """A missing or unusable input, reported without a private path."""


class DataError(ValueError):
    """The index or a package is structurally invalid."""


class PackageError(ValueError):
    """A package file exists but cannot be used safely."""


@dataclass
class Finding:
    item_index: int
    label: str
    side: str
    code: str
    detail: str = ""


@dataclass
class Report:
    changes: int = 0
    valid_items: int = 0
    invalid_items: int = 0
    side_counts: dict[str, Counter] = field(
        default_factory=lambda: {side: Counter() for side in SIDES}
    )
    identity_counts: Counter = field(default_factory=Counter)
    search_counts: Counter = field(default_factory=Counter)
    map_counts: Counter = field(default_factory=Counter)
    unbound_counts: Counter = field(default_factory=Counter)
    unbound_items: int = 0
    findings: list[Finding] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.findings and self.invalid_items == 0

    def finding_counts(self) -> Counter:
        return Counter(finding.code for finding in self.findings)


def _is_link(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        return bool(hasattr(os.path, "isjunction") and os.path.isjunction(path))
    except OSError:
        return True


def _safe_fragment(value: Any, limit: int = 64) -> str:
    """Return an ASCII diagnostic fragment, never a private path or secret."""
    text = "" if value is None else str(value)
    if (
        any(pattern.search(text) for pattern in PRIVATE_PATH_RES)
        or PRIVATE_KEY_RE.search(text)
        or SECRET_VALUE_RE.search(text)
        or SECRET_QUERY_RE.search(text)
        or TOKEN_RE.search(text)
    ):
        return "[redacted]"
    text = text.encode("unicode_escape").decode("ascii")
    return text[:limit]


def _display_path(path: Path) -> str:
    try:
        return path.resolve().relative_to(PROJECT_ROOT).as_posix()
    except (OSError, ValueError):
        return path.name


def _checked_file(path: Path, root: Path, limit: int) -> Path | None:
    """Return a safe regular file, or None when it does not exist."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise PackageError("文件无法读取") from exc
    if _is_link(path) or not stat.S_ISREG(info.st_mode):
        raise PackageError("拒绝链接或非常规文件")
    resolved = path.resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise PackageError("文件越过允许的目录") from exc
    if info.st_size > limit:
        raise PackageError("文件超过大小上限")
    return resolved


def _load_json(path: Path, root: Path, limit: int) -> Any | None:
    safe_path = _checked_file(path, root, limit)
    if safe_path is None:
        return None
    try:
        raw = safe_path.read_bytes()
    except OSError as exc:
        raise PackageError("文件无法读取") from exc
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise PackageError("文件不是 UTF-8") from exc
    try:
        return json.loads(text)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise PackageError("JSON 无法解析") from exc


def _safe_id(item: dict[str, Any], index: int) -> str:
    value = item.get("id")
    if isinstance(value, str) and ID_RE.fullmatch(value):
        return value
    return f"item[{index}]"


def _label(item: dict[str, Any], index: int) -> str:
    value = item.get("id")
    if isinstance(value, str) and ID_RE.fullmatch(value):
        return f"item[{index}] id={value}"
    return f"item[{index}]"


def _text_or_none(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value or None


def _as_year(value: Any) -> int | None:
    """Accept an integer year or a four-digit string year."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        year = value
    elif isinstance(value, str) and re.fullmatch(r"\d{4}", value.strip()):
        year = int(value.strip())
    else:
        return None
    return year if YEAR_MIN <= year <= YEAR_MAX else None


def _public_fields(record: dict[str, Any]) -> dict[str, Any]:
    return {name: record.get(name) for name in LINK_FIELDS}


def _same_public(left: dict[str, Any], right: dict[str, Any]) -> bool:
    return _public_fields(left) == _public_fields(right)


def _contains_private_or_sensitive(value: str) -> str | None:
    if any(pattern.search(value) for pattern in PRIVATE_PATH_RES):
        return "private_path"
    if PRIVATE_KEY_RE.search(value):
        return "private_key"
    if TOKEN_RE.search(value):
        return "token"
    if SECRET_QUERY_RE.search(value):
        return "secret"
    for match in SECRET_VALUE_RE.finditer(value):
        if not PLACEHOLDER_RE.match(match.group(1)):
            return "secret"
    return None


def _scan_values(value: Any, path: str, findings: list[tuple[str, str]]) -> None:
    """Reject private paths/secrets anywhere in an item, one level at a time."""
    if isinstance(value, str):
        problem = _contains_private_or_sensitive(value)
        if problem:
            findings.append((problem, path))
        return
    if isinstance(value, list):
        for index, child in enumerate(value):
            _scan_values(child, f"{path}[{index}]", findings)
        return
    if isinstance(value, dict):
        for name, child in value.items():
            if not isinstance(name, str):
                findings.append(("bad_field", path))
                continue
            if SENSITIVE_KEY_RE.search(name):
                findings.append(("sensitive_field", "[redacted-field]"))
                continue
            _scan_values(child, f"{path}.{_safe_fragment(name)}", findings)


def _validate_text(
    value: Any,
    field_name: str,
    *,
    allow_none: bool,
    allow_empty: bool,
    maximum: int,
) -> tuple[str | None, str | None]:
    """Return (normalized text, problem code)."""
    if value is None:
        return (None, None) if allow_none else (None, f"{field_name}:null")
    if not isinstance(value, str):
        return None, f"{field_name}:type"
    if len(value) > maximum:
        return None, f"{field_name}:length"
    if CONTROL_RE.search(value):
        return None, f"{field_name}:control"
    normalized = value.strip() if field_name not in ("source",) else value
    if not normalized and not allow_empty:
        return None, f"{field_name}:empty"
    return normalized, None


def _validate_item_code(
    value: Any,
    field_name: str,
    *,
    allow_none: bool,
    allow_empty: bool,
) -> tuple[str | None, str | None]:
    """Item codes may be one six-digit code or a semicolon list for multi-unit rows."""
    text, problem = _validate_text(
        value,
        field_name,
        allow_none=allow_none,
        allow_empty=allow_empty,
        maximum=256,
    )
    if problem or not text:
        return text, problem
    if not ITEM_CODE_RE.fullmatch(text):
        return None, f"{field_name}:invalid"
    return text, None


def _validate_link(value: Any) -> tuple[dict[str, Any] | None, list[str]]:
    problems: list[str] = []
    if value is None:
        return None, problems
    if not isinstance(value, dict):
        return None, ["link:type"]
    keys = set(value)
    missing = set(LINK_FIELDS) - keys
    extra = keys - set(LINK_FIELDS)
    if missing:
        problems.append("link:missing")
    if extra:
        problems.append("link:unexpected")
    if problems:
        return None, problems

    feature_id, problem = _validate_text(
        value["featureId"], "featureId", allow_none=False, allow_empty=False, maximum=128
    )
    if problem or feature_id is None or not FEATURE_ID_RE.fullmatch(feature_id):
        problems.append("featureId:invalid")
    code, problem = _validate_text(
        value["code"], "code", allow_none=False, allow_empty=False, maximum=6
    )
    if problem or code is None or not CODE_RE.fullmatch(code):
        problems.append("code:invalid")
    name, problem = _validate_text(
        value["name"], "name", allow_none=False, allow_empty=False, maximum=256
    )
    if problem:
        problems.append("name:invalid")
    level, problem = _validate_text(
        value["level"], "level", allow_none=False, allow_empty=False, maximum=16
    )
    if problem or level is None or level.lower() not in LEVELS:
        problems.append("level:invalid")
    province_code, problem = _validate_text(
        value["provinceCode"],
        "provinceCode",
        allow_none=False,
        allow_empty=False,
        maximum=6,
    )
    if problem or province_code is None or not CODE_RE.fullmatch(province_code):
        problems.append("provinceCode:invalid")
    province_name, problem = _validate_text(
        value["provinceName"],
        "provinceName",
        allow_none=False,
        allow_empty=False,
        maximum=128,
    )
    if problem:
        problems.append("provinceName:invalid")
    year = _as_year(value["year"])
    if year is None:
        problems.append("year:invalid")
    kind = value["kind"]
    if kind is not None:
        _, problem = _validate_text(
            kind, "kind", allow_none=True, allow_empty=True, maximum=256
        )
        if problem:
            problems.append("kind:invalid")
    if problems:
        return None, problems
    normalized = {name: value[name] for name in LINK_FIELDS}
    normalized["year"] = year
    return normalized, []


def _validate_item(
    value: Any, index: int
) -> tuple[dict[str, Any] | None, list[Finding]]:
    """Validate one raw index item and normalize nullable identity fields."""
    findings: list[Finding] = []
    label = f"item[{index}]"
    if not isinstance(value, dict):
        return None, [Finding(index, label, "record", "schema", "item:type")]

    id_text = value.get("id")
    if isinstance(id_text, str) and ID_RE.fullmatch(id_text):
        label = f"item[{index}] id={id_text}"

    def add(code: str, detail: str = "") -> None:
        findings.append(Finding(index, label, "record", code, detail))

    keys = set(value)
    missing = set(ITEM_FIELDS) - keys
    extra = keys - set(ITEM_FIELDS)
    if missing:
        add("schema", f"missing={len(missing)}")
    if extra:
        add("schema", f"unexpected={len(extra)}")
    if missing or extra:
        return None, findings

    scanned: list[tuple[str, str]] = []
    _scan_values(value, "item", scanned)
    for code, path_name in scanned:
        add(code, path_name)
    if scanned:
        return None, findings

    id_value, problem = _validate_text(
        value["id"], "id", allow_none=False, allow_empty=False, maximum=128
    )
    if problem or id_value is None or not ID_RE.fullmatch(id_value):
        add("schema", "id:invalid")
    year = _as_year(value["year"])
    if year is None:
        add("schema", "year:invalid")
    for name, maximum, allow_empty in (
        ("title", 1024, False),
        ("type", 64, False),
        ("province", 128, True),
        ("name", 256, False),
        ("level", 16, False),
        ("source", 8192, False),
    ):
        normalized, problem = _validate_text(
            value[name],
            name,
            allow_none=False,
            allow_empty=allow_empty,
            maximum=maximum,
        )
        if problem:
            add("schema", f"{name}:invalid")
        elif name == "level" and normalized is not None and normalized.lower() not in LEVELS:
            add("schema", "level:invalid")

    _, problem = _validate_item_code(
        value["code"], "code", allow_none=False, allow_empty=True
    )
    if problem:
        add("schema", f"code:invalid")

    for field_name in ("beforeName", "afterName"):
        _, problem = _validate_text(
            value[field_name],
            field_name,
            allow_none=True,
            allow_empty=True,
            maximum=256,
        )
        if problem:
            add("schema", f"{field_name}:invalid")
    for field_name in ("beforeCode", "afterCode"):
        _, problem = _validate_item_code(
            value[field_name], field_name, allow_none=True, allow_empty=True
        )
        if problem:
            add("schema", f"{field_name}:invalid")

    links: dict[str, dict[str, Any] | None] = {}
    for side in SIDES:
        link, problems = _validate_link(value[side])
        for problem in problems:
            add("schema", problem)
        links[side] = link

    if findings:
        return None, findings

    normalized = {name: value[name] for name in ITEM_FIELDS}
    normalized["year"] = year
    normalized["level"] = str(value["level"]).lower()
    normalized["province"] = _text_or_none(value["province"]) or ""
    normalized["name"] = _text_or_none(value["name"]) or ""
    normalized["code"] = _text_or_none(value["code"]) or ""
    normalized["beforeName"] = _text_or_none(value["beforeName"])
    normalized["beforeCode"] = _text_or_none(value["beforeCode"])
    normalized["afterName"] = _text_or_none(value["afterName"])
    normalized["afterCode"] = _text_or_none(value["afterCode"])
    normalized["before"] = links["before"]
    normalized["after"] = links["after"]
    return normalized, findings


class SearchYear:
    """Search records for one year, indexed without loading geometry."""

    def __init__(self, year: int, records: list[dict[str, Any]]):
        self.year = year
        self.by_feature: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.by_code: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.by_name: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.province_codes_by_label: dict[str, set[str]] = defaultdict(set)
        for record in records:
            if not isinstance(record, dict):
                raise PackageError("search 记录不是对象")
            if record.get("year") != year or isinstance(record.get("year"), bool):
                raise PackageError("search 记录年份不符")
            feature_id = record.get("featureId")
            if not isinstance(feature_id, str) or not feature_id:
                raise PackageError("search 记录缺少 featureId")
            self.by_feature[feature_id].append(record)
            code = _text_or_none(record.get("code"))
            name = _text_or_none(record.get("name"))
            if code:
                self.by_code[code].append(record)
            if name:
                self.by_name[name].append(record)
            province_code = _text_or_none(record.get("provinceCode"))
            province_name = _text_or_none(record.get("provinceName"))
            if province_code and province_name:
                self.province_codes_by_label[province_name].add(province_code)
            if isinstance(record.get("level"), str) and record["level"].lower() == "province":
                own_code = code or province_code
                if own_code:
                    for label in (name, province_code, province_name):
                        if label:
                            self.province_codes_by_label[label].add(own_code)


class Shard:
    """Property-only view of one map shard."""

    def __init__(self, year: int, level: str, province_code: str, features: list[Any]):
        self.year = year
        self.level = level
        self.province_code = province_code
        self.by_feature: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for feature in features:
            if not isinstance(feature, dict) or not isinstance(feature.get("properties"), dict):
                raise PackageError("地图要素格式错误")
            properties = feature["properties"]
            feature_id = properties.get("featureId")
            if not isinstance(feature_id, str) or not feature_id:
                raise PackageError("地图要素缺少 featureId")
            self.by_feature[feature_id].append(_public_fields(properties))


class PackageReader:
    """Lazy, bounded reader for search files and map shards."""

    def __init__(self, root: Path):
        self.root = root.resolve()
        self._search_cache: OrderedDict[int, SearchYear | None] = OrderedDict()
        self._search_errors: dict[int, str] = {}
        self._shard_cache: OrderedDict[tuple[int, str, str], Shard | None] = OrderedDict()
        self._shard_errors: dict[tuple[int, str, str], str] = {}

    @staticmethod
    def _put(cache: OrderedDict, key: Any, value: Any, limit: int) -> None:
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > limit:
            cache.popitem(last=False)

    def search(self, year: int) -> SearchYear | None:
        if year in self._search_errors:
            raise PackageError(self._search_errors[year])
        if year in self._search_cache:
            self._search_cache.move_to_end(year)
            return self._search_cache[year]
        path = self.root / f"{year:04d}" / "search.json"
        try:
            payload = _load_json(path, self.root, MAX_PACKAGE_BYTES)
            if payload is None:
                result = None
            else:
                records = payload.get("results") if isinstance(payload, dict) else payload
                if not isinstance(records, list):
                    raise PackageError("search 缺少 results 数组")
                result = SearchYear(year, records)
        except PackageError as exc:
            reason = str(exc) or "search 无法读取"
            self._search_errors[year] = reason
            raise PackageError(reason) from exc
        self._put(self._search_cache, year, result, SEARCH_CACHE_LIMIT)
        return result

    def shard(self, year: int, level: str, province_code: str) -> Shard | None:
        key = (year, level, province_code)
        if key in self._shard_errors:
            raise PackageError(self._shard_errors[key])
        if key in self._shard_cache:
            self._shard_cache.move_to_end(key)
            return self._shard_cache[key]
        if level == "province":
            path = self.root / f"{year:04d}" / "features" / "province" / "all.json"
        else:
            path = (
                self.root
                / f"{year:04d}"
                / "features"
                / level
                / f"{province_code}.json"
            )
        try:
            payload = _load_json(path, self.root, MAX_PACKAGE_BYTES)
            if payload is None:
                result = None
            else:
                if (
                    not isinstance(payload, dict)
                    or payload.get("type") != "FeatureCollection"
                    or not isinstance(payload.get("features"), list)
                ):
                    raise PackageError("地图分片不是 FeatureCollection")
                result = Shard(year, level, province_code, payload["features"])
        except PackageError as exc:
            reason = str(exc) or "地图分片无法读取"
            self._shard_errors[key] = reason
            raise PackageError(reason) from exc
        self._put(self._shard_cache, key, result, SHARD_CACHE_LIMIT)
        return result


def _resolve_identity(
    search: SearchYear,
    name: str | None,
    code: str | None,
    level: str,
    province: str,
) -> list[dict[str, Any]]:
    """Mirror tools/link_changes.py's conservative exact-match lookup."""
    if name is None and code is None:
        return []
    pool = search.by_code.get(code, ()) if code is not None else search.by_name.get(name, ())
    province_targets: set[str] | None = None
    if province:
        if CODE_RE.fullmatch(province):
            province_targets = {province}
        else:
            resolved = search.province_codes_by_label.get(province)
            if resolved:
                province_targets = set(resolved)
    candidates: list[dict[str, Any]] = []
    for record in pool:
        if name is not None and _text_or_none(record.get("name")) != name:
            continue
        if code is not None and _text_or_none(record.get("code")) != code:
            continue
        record_level = _text_or_none(record.get("level"))
        if record_level is None or record_level.lower() != level:
            continue
        if province:
            record_code = _text_or_none(record.get("provinceCode"))
            record_name = _text_or_none(record.get("provinceName"))
            if province_targets is not None:
                if record_code not in province_targets:
                    continue
            elif province not in (record_code, record_name):
                continue
        candidates.append(record)
    return candidates


def _add_side_finding(
    report: Report,
    item: dict[str, Any],
    index: int,
    side: str,
    code: str,
    detail: str = "",
) -> None:
    report.findings.append(
        Finding(index, _label(item, index), side, code, detail)
    )


def _check_bound_side(
    report: Report,
    item: dict[str, Any],
    index: int,
    side: str,
    expected_year: int,
    reader: PackageReader,
) -> str:
    """Check one non-null link. Return one of: verified/multi_match/unlocated/mismatch."""
    link = item[side]
    assert isinstance(link, dict)
    name_key, code_key = SIDE_IDENTITY[side]
    name = item[name_key]
    code = item[code_key]
    level = item["level"]
    province = item["province"]
    # A province-level event may merge or rename provinces; the event province
    # normally describes the after side and cannot constrain its predecessor.
    if side == "before" and level == "province":
        province = ""

    multi = False
    missing = False
    mismatch = False

    if link["year"] != expected_year:
        mismatch = True
        _add_side_finding(
            report, item, index, side, "year_mismatch",
            f"expected={expected_year} actual={link['year']}",
        )

    try:
        search = reader.search(expected_year)
    except PackageError:
        report.identity_counts["package_error"] += 1
        report.search_counts["package_error"] += 1
        report.map_counts["package_error"] += 1
        _add_side_finding(report, item, index, side, "package_invalid", "search")
        return "unlocated"
    if search is None:
        report.identity_counts["package_missing"] += 1
        report.search_counts["package_missing"] += 1
        report.map_counts["package_missing"] += 1
        _add_side_finding(report, item, index, side, "package_missing", f"year={expected_year}")
        return "unlocated"

    # 1) Independent identity lookup: never accept a first hit among several.
    if name is None and code is None:
        report.identity_counts["missing_identity"] += 1
        mismatch = True
        _add_side_finding(report, item, index, side, "identity_missing")
    else:
        candidates = _resolve_identity(search, name, code, level, province)
        if not candidates:
            report.identity_counts["none"] += 1
            mismatch = True
            _add_side_finding(report, item, index, side, "identity_none")
        elif len(candidates) > 1:
            report.identity_counts["multiple"] += 1
            multi = True
            _add_side_finding(
                report, item, index, side, "identity_multi",
                f"identity={len(candidates)}",
            )
        else:
            report.identity_counts["unique"] += 1
            if not _same_public(candidates[0], link):
                mismatch = True
                _add_side_finding(report, item, index, side, "identity_link_mismatch")

    # 2) Verify the linked object against the exact search record.
    records = search.by_feature.get(link["featureId"], ())
    if not records:
        report.search_counts["none"] += 1
        missing = True
        _add_side_finding(report, item, index, side, "search_none", "featureId")
    elif len(records) > 1:
        report.search_counts["multiple"] += 1
        multi = True
        _add_side_finding(
            report, item, index, side, "search_multi",
            f"search={len(records)}",
        )
    else:
        if _same_public(records[0], link):
            report.search_counts["unique"] += 1
        else:
            report.search_counts["mismatch"] += 1
            mismatch = True
            _add_side_finding(report, item, index, side, "search_link_mismatch")

    # 3) Verify the same feature in exactly the expected map shard.
    try:
        shard = reader.shard(expected_year, level, link["provinceCode"])
    except PackageError:
        report.map_counts["package_error"] += 1
        missing = True
        _add_side_finding(report, item, index, side, "package_invalid", "map")
        shard = None
    if shard is None:
        report.map_counts["package_missing"] += 1
        missing = True
        _add_side_finding(
            report, item, index, side, "map_none",
            f"shard={expected_year}/{level}/{link['provinceCode']}",
        )
    else:
        features = shard.by_feature.get(link["featureId"], ())
        if not features:
            report.map_counts["none"] += 1
            missing = True
            _add_side_finding(report, item, index, side, "map_none", "feature")
        elif len(features) > 1:
            report.map_counts["multiple"] += 1
            multi = True
            _add_side_finding(
                report, item, index, side, "map_multi",
                f"map={len(features)}",
            )
        elif _same_public(features[0], link):
            report.map_counts["unique"] += 1
        else:
            report.map_counts["mismatch"] += 1
            mismatch = True
            _add_side_finding(report, item, index, side, "map_link_mismatch")

    if multi:
        return "multi_match"
    if missing:
        return "unlocated"
    if mismatch:
        return "mismatch"
    return "verified"


def _check_unbound_side(
    report: Report,
    item: dict[str, Any],
    index: int,
    side: str,
    expected_year: int,
    reader: PackageReader,
) -> str:
    """Check a null link whose identity fields are present."""
    name_key, code_key = SIDE_IDENTITY[side]
    name = item[name_key]
    code = item[code_key]
    level = item["level"]
    province = item["province"]
    if side == "before" and level == "province":
        province = ""

    if not 1 <= expected_year <= 9999:
        report.identity_counts["package_missing"] += 1
        report.search_counts["absent"] += 1
        report.map_counts["absent"] += 1
        report.unbound_counts["package_missing"] += 1
        return "unbound_unlocated"

    try:
        search = reader.search(expected_year)
    except PackageError:
        report.identity_counts["package_error"] += 1
        report.search_counts["package_error"] += 1
        report.map_counts["package_error"] += 1
        report.unbound_counts["package_invalid"] += 1
        return "unbound_unlocated"
    if search is None:
        report.identity_counts["package_missing"] += 1
        report.search_counts["package_missing"] += 1
        report.map_counts["package_missing"] += 1
        report.unbound_counts["package_missing"] += 1
        return "unbound_unlocated"

    report.search_counts["absent"] += 1
    report.map_counts["absent"] += 1
    # Diagnose each explicitly paired unit independently. Only flag a conflict
    # when the year/level search index supplies a unique, unambiguous witness.
    names = re.split(r"\s*[；;,，、]\s*", name) if name else []
    codes = re.split(r"\s*[；;,，、/]\s*", code) if code else []
    pairs = list(zip(names, codes)) if len(names) == len(codes) else []
    if len(names) == len(codes) == 1:
        pairs = [(names[0], codes[0])]
    for part_name, part_code in pairs:
        exact = _resolve_identity(search, part_name, part_code, level, "")
        local = _resolve_identity(search, part_name, None, level, province)
        if province and len(exact) == 1 and not _resolve_identity(search, part_name, part_code, level, province):
            _add_side_finding(report, item, index, side, "unbound_cross_province")
        elif len(codes) > 1 and len(local) == 1 and local[0].get("code") != part_code:
            _add_side_finding(report, item, index, side, "unbound_compound_code_mismatch")
    candidates = _resolve_identity(search, name, code, level, province)
    if not candidates:
        report.identity_counts["none"] += 1
        report.unbound_counts["no_match"] += 1
        return "unbound_unlocated"
    if len(candidates) > 1:
        report.identity_counts["multiple"] += 1
        report.unbound_counts["multi_match"] += 1
        return "unbound_multi_match"
    report.identity_counts["unique"] += 1
    candidate = candidates[0]
    candidate_link, problems = _validate_link(candidate)
    if not problems and candidate_link is not None and candidate_link["year"] == expected_year:
        try:
            shard = reader.shard(expected_year, level, candidate_link["provinceCode"])
        except PackageError:
            report.unbound_counts["map_invalid"] += 1
            _add_side_finding(report, item, index, side, "package_invalid", "map")
            return "unlocated"
        if shard is None or not shard.by_feature.get(candidate_link["featureId"]):
            report.unbound_counts["missing_map_clue"] += 1
            return "unbound_missing_map"
        features = shard.by_feature[candidate_link["featureId"]]
        if len(features) != 1 or not _same_public(features[0], candidate_link):
            report.unbound_counts["map_inconsistent"] += 1
            _add_side_finding(report, item, index, side, "unbound_map_inconsistent")
            return "mismatch"
    else:
        report.unbound_counts["search_invalid"] += 1
        _add_side_finding(report, item, index, side, "package_invalid", "search record")
        return "mismatch"
    report.unbound_counts["stale_unique"] += 1
    _add_side_finding(report, item, index, side, "unbound_unique")
    return "mismatch"


def _check_item_relations(
    report: Report, item: dict[str, Any], index: int
) -> None:
    """Cross-check event-level fields against the linked public records."""
    before_link = item["before"]
    after_link = item["after"]
    links = [link for link in (before_link, after_link) if isinstance(link, dict)]
    if not links:
        report.unbound_items += 1
        return

    level = item["level"]
    province = item["province"]
    for side in SIDES:
        link = item[side]
        if not isinstance(link, dict):
            continue
        if link["level"] != level:
            _add_side_finding(report, item, index, side, "level_mismatch")
        if level == "province" and (link["code"] != link["provinceCode"] or link["name"] != link["provinceName"]):
            _add_side_finding(report, item, index, side, "province_identity_mismatch")
        if province and not (side == "before" and level == "province") and province not in (link["provinceCode"], link["provinceName"]):
            _add_side_finding(report, item, index, side, "province_mismatch")

    expected = after_link
    if not isinstance(expected, dict):
        if item["afterName"] is None and item["afterCode"] is None:
            expected = before_link
        else:
            expected = None
    if isinstance(expected, dict):
        if item["name"] and item["name"] != expected["name"]:
            _add_side_finding(report, item, index, "record", "name_mismatch")
        if item["code"] and item["code"] != expected["code"]:
            _add_side_finding(report, item, index, "record", "code_mismatch")


def check_index(index_path: Path, packages_root: Path) -> Report:
    index_path = index_path.resolve()
    packages_root = packages_root.resolve()
    if not index_path.is_file() or _is_link(index_path):
        raise SetupError("public/changes/index.json 缺失或不是常规文件")
    if not packages_root.is_dir() or _is_link(packages_root):
        raise SetupError("runtime/cloud-release/packages 缺失或不是常规目录")

    payload = _load_json(index_path, index_path.parent, MAX_INDEX_BYTES)
    if payload is None:
        raise SetupError("index.json 不存在")
    report = Report()
    if not isinstance(payload, list):
        report.invalid_items = 1
        report.findings.append(
            Finding(0, "index", "record", "schema", "index:not_array")
        )
        return report

    report.changes = len(payload)
    seen_ids: set[str] = set()
    reader = PackageReader(packages_root)
    valid_items: list[tuple[int, dict[str, Any]]] = []

    for index, raw in enumerate(payload):
        item, problems = _validate_item(raw, index)
        report.findings.extend(problems)
        if item is None:
            report.invalid_items += 1
            continue
        item_id = item["id"]
        if item_id in seen_ids:
            report.invalid_items += 1
            report.findings.append(
                Finding(index, _label(item, index), "record", "duplicate_id")
            )
            continue
        seen_ids.add(item_id)
        valid_items.append((index, item))

    report.valid_items = len(valid_items)
    for index, item in valid_items:
        year = item["year"]
        for side, expected_year in (("before", year - 1), ("after", year)):
            name_key, code_key = SIDE_IDENTITY[side]
            has_identity = item[name_key] is not None or item[code_key] is not None
            link = item[side]
            if not isinstance(link, dict):
                if not has_identity:
                    report.identity_counts["absent"] += 1
                    report.search_counts["absent"] += 1
                    report.map_counts["absent"] += 1
                    status = "absent"
                else:
                    status = _check_unbound_side(
                        report, item, index, side, expected_year, reader
                    )
            else:
                status = _check_bound_side(
                    report, item, index, side, expected_year, reader
                )
            report.side_counts[side][status] += 1
        _check_item_relations(report, item, index)
    return report


def _summary(report: Report) -> dict[str, Any]:
    return {
        "changes": report.changes,
        "valid_items": report.valid_items,
        "invalid_items": report.invalid_items,
        "sides": {
            side: dict(sorted(report.side_counts[side].items()))
            for side in SIDES
        },
        "identity": dict(sorted(report.identity_counts.items())),
        "search": dict(sorted(report.search_counts.items())),
        "map": dict(sorted(report.map_counts.items())),
        "unbound": {
            "reasons": dict(sorted(report.unbound_counts.items())),
            "items_without_link": report.unbound_items,
        },
        "findings": dict(sorted(report.finding_counts().items())),
        "passed": report.ok,
    }


def _print_human(report: Report, index_path: Path, max_details: int) -> None:
    print(f"index: {_display_path(index_path)} ({report.changes} changes)")
    print(
        "items: "
        f"valid={report.valid_items} invalid={report.invalid_items}"
    )
    for side in SIDES:
        counts = report.side_counts[side]
        print(
            f"{side}: "
            + ", ".join(
                f"{status}={counts[status]}"
                for status in (
                    "verified",
                    "absent",
                    "unbound_unlocated",
                    "unbound_multi_match",
                    "unbound_missing_map",
                    "unlocated",
                    "multi_match",
                    "mismatch",
                )
                if counts[status]
            )
        )
    for label, counts in (
        ("identity", report.identity_counts),
        ("search", report.search_counts),
        ("map", report.map_counts),
    ):
        if counts:
            print(f"{label}: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    unbound_sides = sum(
        report.side_counts[side][status]
        for side in SIDES
        for status in ("unbound_unlocated", "unbound_multi_match", "unbound_missing_map")
    )
    print(
        "unbound: "
        f"sides={unbound_sides}, items_without_link={report.unbound_items}"
        + (
            "; " + ", ".join(f"{k}={v}" for k, v in sorted(report.unbound_counts.items()))
            if report.unbound_counts
            else ""
        )
    )
    counts = report.finding_counts()
    if not report.findings:
        print(
            "PASS: all linked features are unique and agree across search and map shards"
            + (f"; {unbound_sides} unbound side(s) counted separately" if unbound_sides else "")
        )
        return
    print(
        f"FAIL: {len(report.findings)} finding(s); "
        + ", ".join(f"{code}={count}" for code, count in sorted(counts.items()))
    )
    shown = 0
    for finding in report.findings:
        if max_details and shown >= max_details:
            break
        line = f"  {finding.label} side={finding.side} {finding.code}"
        if finding.detail:
            line += f" ({_safe_fragment(finding.detail, 120)})"
        print(line)
        shown += 1
    remaining = len(report.findings) - shown
    if remaining > 0:
        print(f"  ... {remaining} more finding(s) omitted")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index", type=Path, default=DEFAULT_INDEX)
    parser.add_argument("--packages", type=Path, default=DEFAULT_PACKAGES)
    parser.add_argument("--json", action="store_true", help="print machine-readable summary only")
    parser.add_argument(
        "--max-details",
        type=int,
        default=DEFAULT_MAX_DETAILS,
        help="maximum finding lines to print (0 prints none)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
    args = parse_args(argv)
    try:
        report = check_index(args.index, args.packages)
    except SetupError as exc:
        print(f"BLOCKED: {exc}")
        return 2
    except (PackageError, DataError) as exc:
        print(f"FAIL: {_safe_fragment(exc)}")
        return 1
    except OSError:
        print("FAIL: 校验过程中无法读取输入")
        return 1

    if args.json:
        print(json.dumps(_summary(report), ensure_ascii=False, sort_keys=True))
    else:
        _print_human(report, args.index, max(0, args.max_details))
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
