"""Read and validate public parent-relation static data from an explicit root.

The protocol is the one already consumed by web-next/src/atlas/parentRelations.js
in the mainline frontend (public parent-relation index v2 + compact shard v1):

* ``index.json`` has schema ``ctamap.public-parent-relation-index.v2``, a
  ``sourceVersionId`` and ``years[year][provinceCode] -> {key, bytes, sha256}``.
* every shard lives at ``by-year/YYYY/XXXXXX.json`` with schema
  ``ctamap.public-parent-relation.compact.v1``.

This module is intentionally shared by ``server/serve.py`` and
``cloud/package_site.py``.  The data root is never implicit: it must come from
an explicit argument, ``CTAMAP_RELATIONS_ROOT`` or ``runtime/paths.json`` (the
same precedence as ``local_paths.py``).  Whenever a root is configured an
expected ``sourceVersionId`` (64-hex) is REQUIRED through an explicit argument,
``CTAMAP_RELATIONS_SOURCE_VERSION_ID`` or the same ``runtime/paths.json`` key;
an optional ``CTAMAP_RELATIONS_INDEX_SHA256`` pins the exact index bytes.
Missing/invalid pins fail closed before any shard is exposed.  Missing data is
reported as an unavailable/not-found error so callers can degrade to a normal
404 without mounting a wrong tree or leaking filesystem paths.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
import re
import stat
from pathlib import Path

INDEX_SCHEMA = "ctamap.public-parent-relation-index.v2"
FILE_SCHEMA = "ctamap.public-parent-relation.compact.v1"
FIRST_YEAR = 1949
LAST_YEAR = 2026
RELATIONS_ROOT_ENV = "CTAMAP_RELATIONS_ROOT"
SOURCE_VERSION_ENV = "CTAMAP_RELATIONS_SOURCE_VERSION_ID"
INDEX_SHA256_ENV = "CTAMAP_RELATIONS_INDEX_SHA256"
PATHS_FILE_ENV = "CTAMAP_PATHS_FILE"

KEY_RE = re.compile(r"^by-year/([0-9]{4})/([0-9]{6})\.json$")
YEAR_RE = re.compile(r"^[0-9]{4}$")
PROVINCE_RE = re.compile(r"^[0-9]{6}$")
SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class RelationsDataError(ValueError):
    """Safe data/config error. Messages never include absolute paths."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _is_link(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        if hasattr(os.path, "isjunction") and os.path.isjunction(path):
            return True
        try:
            info = path.lstat()
        except FileNotFoundError:
            return False
        return stat.S_ISLNK(info.st_mode)
    except OSError:
        return True


def _resolve_relative(raw: str, site_root: Path) -> Path:
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = site_root / path
    return path.resolve()


def _paths_file(site_root: Path) -> Path:
    override = os.environ.get(PATHS_FILE_ENV)
    if override and override.strip():
        return _resolve_relative(override.strip(), site_root)
    return site_root / "runtime" / "paths.json"


def _load_paths_config(site_root: Path) -> dict | None:
    config_path = _paths_file(site_root)
    if not config_path.is_file():
        return None
    try:
        raw_text = config_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise RelationsDataError("config_invalid", "relations path config is unreadable") from exc
    try:
        data = json.loads(raw_text)
    except ValueError as exc:
        raise RelationsDataError("config_invalid", "relations path config is not valid JSON") from exc
    if not isinstance(data, dict):
        raise RelationsDataError("config_invalid", "relations path config must be a JSON object")
    return data


def resolve_root(site_root: Path, explicit=None) -> Path | None:
    """Resolve the relation data root without any implicit fallback path.

    Precedence: explicit argument, env var, runtime/paths.json key.  Returns
    None when nothing is configured.  The returned path is not required to
    exist; callers distinguish "not configured" from "configured but missing".
    """
    site_root = Path(site_root)
    if explicit is not None and str(explicit).strip():
        return _resolve_relative(str(explicit).strip(), site_root)
    env_value = os.environ.get(RELATIONS_ROOT_ENV)
    if env_value and env_value.strip():
        return _resolve_relative(env_value.strip(), site_root)
    data = _load_paths_config(site_root)
    if data is None:
        return None
    value = data.get(RELATIONS_ROOT_ENV)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise RelationsDataError("config_invalid", "relations path config key is invalid")
    return _resolve_relative(value.strip(), site_root)


def _resolve_setting(site_root: Path, env_name: str, explicit=None) -> str | None:
    if explicit is not None and str(explicit).strip():
        return str(explicit).strip()
    env_value = os.environ.get(env_name)
    if env_value is not None and env_value.strip():
        return env_value.strip()
    data = _load_paths_config(site_root)
    if data is None:
        return None
    value = data.get(env_name)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise RelationsDataError("config_invalid", f"{env_name} in relations path config is invalid")
    return value.strip()


@dataclass(frozen=True)
class RelationsConfig:
    """Resolved explicit root plus mandatory version pin and optional index pin."""

    root: Path
    source_version: str
    index_sha256: str | None = None


def resolve_config(site_root: Path, *, root=None, source_version=None,
                   index_sha256=None) -> RelationsConfig | None:
    """Resolve root and pins; pin is REQUIRED whenever a root is configured."""
    resolved_root = resolve_root(site_root, root)
    if resolved_root is None:
        return None
    site_root = Path(site_root)
    source = _resolve_setting(site_root, SOURCE_VERSION_ENV, source_version)
    if source is None:
        raise RelationsDataError(
            "source_version_missing",
            "relations sourceVersionId pin is required when a relations root is configured",
        )
    if not SHA256_RE.fullmatch(source):
        raise RelationsDataError(
            "source_version_invalid", "expected relations sourceVersionId is invalid"
        )
    index_pin = _resolve_setting(site_root, INDEX_SHA256_ENV, index_sha256)
    if index_pin is not None and not SHA256_RE.fullmatch(index_pin):
        raise RelationsDataError(
            "index_sha_invalid", "relations index sha256 pin is invalid"
        )
    return RelationsConfig(
        root=resolved_root,
        source_version=source.lower(),
        index_sha256=index_pin.lower() if index_pin is not None else None,
    )


def expected_source_version() -> str | None:
    """Legacy env-only helper; resolve_config() is the enforced call path."""
    raw = os.environ.get(SOURCE_VERSION_ENV)
    if raw is None or not raw.strip():
        return None
    value = raw.strip()
    if not SHA256_RE.fullmatch(value):
        raise RelationsDataError("source_version_invalid", "expected relations sourceVersionId is invalid")
    return value.lower()


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _parse_json_bytes(raw: bytes, label: str):
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise RelationsDataError("invalid_json", f"{label} is not valid JSON") from exc


class RelationStore:
    """Pinned reader for one explicit public parent-relation root."""

    def __init__(self, root: Path, expected_version: str | None = None,
                 expected_index_sha256: str | None = None):
        if expected_version is None or not str(expected_version).strip():
            raise RelationsDataError(
                "source_version_missing", "relations sourceVersionId pin is required"
            )
        version_text = str(expected_version).strip()
        if not SHA256_RE.fullmatch(version_text):
            raise RelationsDataError(
                "source_version_invalid", "expected relations sourceVersionId is invalid"
            )
        index_sha_text = None
        if expected_index_sha256 is not None and str(expected_index_sha256).strip():
            index_sha_text = str(expected_index_sha256).strip()
            if not SHA256_RE.fullmatch(index_sha_text):
                raise RelationsDataError(
                    "index_sha_invalid", "relations index sha256 pin is invalid"
                )
        self.root = Path(root)
        self.expected_version = version_text.lower()
        self.expected_index_sha256 = index_sha_text.lower() if index_sha_text else None
        self._index_key = None
        self._index = None
        self._index_path = None

    def _require_root(self) -> Path:
        if _is_link(self.root) or not self.root.is_dir():
            raise RelationsDataError("root_missing", "relations root is missing or not a regular directory")
        return self.root.resolve()

    def _safe_relative(self, rel: str) -> Path:
        root = self._require_root()
        if not isinstance(rel, str) or not rel or rel.startswith("/") or "\\" in rel:
            raise RelationsDataError("forbidden", "relations path is invalid")
        if "\x00" in rel or rel.endswith("/"):
            raise RelationsDataError("forbidden", "relations path is invalid")
        parts = rel.split("/")
        if any(not part or part in (".", "..") for part in parts):
            raise RelationsDataError("forbidden", "relations path is invalid")
        current = root
        for part in parts:
            current = current / part
            if _is_link(current):
                raise RelationsDataError("forbidden", "relations path contains a link")
        try:
            resolved = current.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise RelationsDataError("not_found", "relations file is missing") from exc
        if resolved != root and root not in resolved.parents:
            raise RelationsDataError("forbidden", "relations path escapes root")
        try:
            info = resolved.stat()
        except OSError as exc:
            raise RelationsDataError("not_found", "relations file is missing") from exc
        if not stat.S_ISREG(info.st_mode):
            raise RelationsDataError("not_found", "relations target is not a regular file")
        return resolved

    def _index_signature(self):
        try:
            path = self._safe_relative("index.json")
            info = path.stat()
        except RelationsDataError:
            return None
        return (str(path), info.st_mtime_ns, info.st_size)

    def load_index(self) -> dict:
        """Return validated index metadata, caching by index file stat."""
        signature = self._index_signature()
        if signature is None:
            self._index_key = None
            self._index = None
            self._index_path = None
            raise RelationsDataError("index_missing", "relations/index.json is missing")
        if self._index is not None and signature == self._index_key:
            return self._index
        path = self._safe_relative("index.json")
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise RelationsDataError("index_missing", "relations/index.json is missing") from exc
        if not raw:
            raise RelationsDataError("index_invalid", "relations/index.json is empty")
        if (self.expected_index_sha256 is not None
                and _sha256_bytes(raw) != self.expected_index_sha256):
            raise RelationsDataError(
                "index_sha_mismatch", "relations/index.json sha256 mismatch"
            )
        data = _parse_json_bytes(raw, "relations/index.json")
        if not isinstance(data, dict) or data.get("schema") != INDEX_SCHEMA:
            raise RelationsDataError("index_invalid", "relations/index.json schema mismatch")
        source_version = data.get("sourceVersionId")
        if not isinstance(source_version, str) or not source_version.strip():
            raise RelationsDataError("index_invalid", "relations/index.json sourceVersionId is missing")
        if not SHA256_RE.fullmatch(source_version.strip()):
            raise RelationsDataError("index_invalid", "relations/index.json sourceVersionId is invalid")
        if source_version.strip().lower() != self.expected_version:
            raise RelationsDataError("source_version_mismatch", "relations index sourceVersionId mismatch")
        years_raw = data.get("years")
        if not isinstance(years_raw, dict):
            raise RelationsDataError("index_invalid", "relations/index.json years is invalid")
        years: dict[int, dict[str, dict]] = {}
        seen_keys: set[str] = set()
        for year_key, provinces in years_raw.items():
            if not isinstance(year_key, str) or not YEAR_RE.fullmatch(year_key):
                raise RelationsDataError("index_invalid", "relations/index.json year entries are invalid")
            year_num = int(year_key)
            if not (FIRST_YEAR <= year_num <= LAST_YEAR):
                raise RelationsDataError("index_invalid", "relations/index.json year is out of range")
            if not isinstance(provinces, dict):
                raise RelationsDataError("index_invalid", "relations/index.json province entries are invalid")
            year_entries: dict[str, dict] = {}
            for province, entry in provinces.items():
                if not isinstance(province, str) or not PROVINCE_RE.fullmatch(province):
                    raise RelationsDataError("index_invalid", "relations/index.json province entries are invalid")
                if not isinstance(entry, dict):
                    raise RelationsDataError("index_invalid", "relations/index.json entry is invalid")
                key = entry.get("key")
                match = KEY_RE.fullmatch(key) if isinstance(key, str) else None
                if not match or key in seen_keys:
                    raise RelationsDataError("index_invalid", "relations/index.json key is invalid")
                if int(match.group(1)) != year_num or match.group(2) != province:
                    raise RelationsDataError("index_invalid", "relations/index.json key does not match entry scope")
                expected_bytes = entry.get("bytes")
                expected_sha = entry.get("sha256")
                if (type(expected_bytes) is not int or expected_bytes <= 0
                        or not isinstance(expected_sha, str) or not SHA256_RE.fullmatch(expected_sha)):
                    raise RelationsDataError("index_invalid", "relations/index.json pin is invalid")
                province_feature = entry.get("provinceFeatureId")
                if (not isinstance(province_feature, str)
                        or not province_feature.strip()):
                    raise RelationsDataError(
                        "index_invalid", "relations/index.json provinceFeatureId is missing or invalid"
                    )
                seen_keys.add(key)
                year_entries[province] = {
                    "key": key,
                    "bytes": expected_bytes,
                    "sha256": expected_sha.lower(),
                    "provinceFeatureId": province_feature.strip(),
                    "year": year_num,
                    "province": province,
                }
            years[year_num] = year_entries
        self._index_key = signature
        self._index_path = path
        self._index = {
            "raw": raw,
            "sourceVersionId": source_version.strip().lower(),
            "years": years,
        }
        return self._index

    def index_path(self) -> Path:
        self.load_index()
        return self._safe_relative("index.json")

    def get_entry(self, year, province) -> dict | None:
        index = self.load_index()
        try:
            year_num = int(year)
        except (TypeError, ValueError):
            return None
        province_text = str(province)
        return index["years"].get(year_num, {}).get(province_text)

    def _validate_shard(self, entry: dict, path: Path) -> tuple[bytes, dict]:
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise RelationsDataError("shard_missing", "relations shard is missing") from exc
        if len(raw) != entry["bytes"] or _sha256_bytes(raw) != entry["sha256"]:
            raise RelationsDataError("pin_mismatch", "relations index pin mismatch")
        doc = _parse_json_bytes(raw, f"relations/{entry['key']}")
        if not isinstance(doc, dict) or doc.get("schema") != FILE_SCHEMA:
            raise RelationsDataError("shard_invalid", "relations shard schema mismatch")
        doc_year = doc.get("year")
        if isinstance(doc_year, bool):
            raise RelationsDataError("shard_invalid", "relations shard year is invalid")
        if isinstance(doc_year, int):
            year_ok = doc_year == entry["year"]
        elif isinstance(doc_year, str) and YEAR_RE.fullmatch(doc_year):
            year_ok = int(doc_year) == entry["year"]
        else:
            year_ok = False
        if not year_ok:
            raise RelationsDataError("shard_invalid", "relations shard year mismatch")
        if (not isinstance(doc.get("prefectures"), dict)
                or not isinstance(doc.get("counties"), dict)):
            raise RelationsDataError("shard_invalid", "relations shard collections are invalid")
        source_version = doc.get("sourceVersionId")
        if (not isinstance(source_version, str)
                or not SHA256_RE.fullmatch(source_version.strip())
                or source_version.strip().lower() != self._index["sourceVersionId"].lower()):
            raise RelationsDataError("source_version_mismatch", "relations shard sourceVersionId mismatch")
        doc_province = doc.get("provinceFeatureId")
        if (not isinstance(doc_province, str)
                or not doc_province.strip()
                or doc_province.strip() != entry["provinceFeatureId"]):
            raise RelationsDataError("shard_invalid", "relations shard provinceFeatureId mismatch")
        return raw, doc

    def load_shard(self, year, province) -> tuple[Path, dict]:
        """Validate index pin + document contract, then return (path, doc)."""
        try:
            year_num = int(year)
        except (TypeError, ValueError) as exc:
            raise RelationsDataError("not_found", "relations file is missing") from exc
        province_text = str(province)
        if not (FIRST_YEAR <= year_num <= LAST_YEAR) or not PROVINCE_RE.fullmatch(province_text):
            raise RelationsDataError("not_found", "relations file is missing")
        index = self.load_index()
        entry = index["years"].get(year_num, {}).get(province_text)
        if entry is None:
            raise RelationsDataError("not_found", "relations file is missing")
        path = self._safe_relative(entry["key"])
        _raw, doc = self._validate_shard(entry, path)
        return path, doc

    def validate_tree(self) -> dict:
        """Validate every indexed shard and reject extra files; return stats."""
        root = self._require_root()
        entries: dict[str, tuple[Path, int]] = {}
        for current, dirs, files in os.walk(root, topdown=True, followlinks=False):
            base = Path(current)
            relbase = base.relative_to(root)
            dirs.sort()
            files.sort()
            kept = []
            for name in dirs:
                path = base / name
                if _is_link(path):
                    raise RelationsDataError("link_forbidden", "relations/ contains a link")
                kept.append(name)
            dirs[:] = kept
            for name in files:
                path = base / name
                if _is_link(path):
                    raise RelationsDataError("link_forbidden", "relations/ contains a link")
                try:
                    info = path.lstat()
                except OSError as exc:
                    raise RelationsDataError("not_found", "relations file is missing") from exc
                if not stat.S_ISREG(info.st_mode):
                    raise RelationsDataError("link_forbidden", "relations/ contains a non-regular file")
                rel = (relbase / name).as_posix()
                entries[rel] = (path, info.st_size)
        index = self.load_index()
        expected = set()
        for year_entries in index["years"].values():
            for entry in year_entries.values():
                expected.add(entry["key"])
        actual = set(entries) - {"index.json"}
        extra = sorted(actual - expected)
        if extra:
            raise RelationsDataError("unexpected_files", f"relations/ contains unexpected files ({len(extra)})")
        missing = sorted(expected - actual)
        if missing:
            raise RelationsDataError("missing_shards", f"relations/ is missing indexed files ({len(missing)})")
        total_bytes = entries["index.json"][1]
        for year_num in sorted(index["years"]):
            for province in sorted(index["years"][year_num]):
                entry = index["years"][year_num][province]
                path = self._safe_relative(entry["key"])
                raw, _doc = self._validate_shard(entry, path)
                if len(raw) != entries[entry["key"]][1]:
                    raise RelationsDataError("pin_mismatch", "relations index pin mismatch")
                total_bytes += len(raw)
        return {
            "files": len(expected) + 1,
            "byYearFiles": len(expected),
            "bytes": total_bytes,
            "indexBytes": entries["index.json"][1],
            "indexSha256": _sha256_bytes(index["raw"]),
            "sourceVersionId": index["sourceVersionId"],
            "years": len(index["years"]),
            "rels": expected | {"index.json"},
        }


def validate_relations_tree(root: Path, expected_version: str | None = None,
                            expected_index_sha256: str | None = None) -> dict:
    """Validate a tree with a required sourceVersionId pin and optional index pin."""
    if expected_version is None:
        expected_version = os.environ.get(SOURCE_VERSION_ENV, "").strip() or None
    if expected_version is None:
        raise RelationsDataError(
            "source_version_missing",
            "relations sourceVersionId pin is required when a relations root is configured",
        )
    return RelationStore(
        root,
        expected_version=expected_version,
        expected_index_sha256=expected_index_sha256,
    ).validate_tree()
