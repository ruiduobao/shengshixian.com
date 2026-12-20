#!/usr/bin/env python3
"""Single-year native-annual generator stitch entry (reviewable candidate).

This script does not reimplement GIS. It is the minimal final bind/stitch layer:
  1. bind one selected year to a clean R1/R2/NLD effective source manifest;
  2. consume already-produced four-layer exporter output (legacy no-layer
     package values + derived admin layers + shared modern maritime objects);
  3. materialize the canonical native-annual/ tree (4 layers x 4 formats plus
     whole-year no-layer GPKG/SHP/KML/GeoJSON) and index.json;
  4. refuse research-preview/unapproved manifests in real/public mode.

Default mode is metadata-only `plan` (no object reads/hashes). `stitch` is only
for an explicit real exporter output after review. `synthetic-smoke` builds a
tiny synthetic fixture and proves the canonical layout without GIS or big data.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import uuid
import zipfile
from pathlib import Path

sys.dont_write_bytecode = True
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError, OSError):
        pass

FIRST_YEAR = 1949
LAST_YEAR = 2026
FIELDS = ("featureId", "code", "name", "level", "provinceCode", "provinceName", "year", "kind")
FORMATS = ("shp", "kml", "geojson")
PUBLIC_FORMATS = ("gpkg", *FORMATS)
ADMIN_LAYERS = ("province", "prefecture", "county")
LAYER_CODES = ("maritime", "county", "prefecture", "province")
LOCKED_MARITIME = "maritime-v1-df79084baadc"
LOCKED_MARITIME_SOURCE = "df79084baadcca17b61d5424b3b69f0d98c7182b2f3976f90b264fdcb20ab084"
LOCKED_MARITIME_OBJECT_MANIFEST = "aeb9ea568b9ae01334598d875775c9d31a3d559a72f972714a7b8f41be40fa95"
SOURCE_LABELS = frozenset({"R1", "R2", "R1+NLD", "R2+NLD"})
SELECTION_BINDING_SCHEMA = "ctamap.native-annual.selection-binding.v1"
EFFECTIVE_CLEAN_MANIFEST_KIND = "ctamap-effective-clean-source-manifest.v1"
TEAM_REVISED_VERSION = "full-1949-2026-macau-composed-v1"
TEAM_REVISED_YEARS = frozenset({1999})
R2_YEARS = frozenset(range(1995, 2000))
NLD_YEARS = frozenset(range(2011, 2027))
HASH_RE = re.compile(r"^[0-9a-f]{64}$")
VERSION_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
MAX_SMALL_JSON = 5 * 1024 * 1024

# Measured from independently verified 1955 four-layer research output; used
# only as a budget reference for one real year, not as a claim about bytes.
MEASURED_1955_OUTPUT_BYTES = 777805357
RECOMMENDED_REAL_PEAK_BYTES = 1600000000
SCRIPT_PATH_TEXT = Path(__file__).resolve().as_posix()

TOOLS_DIR = Path(__file__).resolve().parent
UPSTREAM_ENTRY = {
    "legacy_builder": (TOOLS_DIR / "build_native_annual.py").as_posix(),
    "four_layer_exporter": (TOOLS_DIR / "layer_pipeline.py").as_posix(),
    "maritime_material_version": LOCKED_MARITIME,
}


class Refusal(Exception):
    """A safety/eligibility/policy refusal."""


class StitchError(Exception):
    """A structural or object integrity error."""


def _is_link(path: Path) -> bool:
    try:
        return path.is_symlink()
    except OSError:
        return True


def _read_small_json(path: Path, label: str):
    path = Path(path)
    if _is_link(path) or not path.is_file():
        raise Refusal(f"{label}不存在或不是普通文件: {path}")
    if path.stat().st_size > MAX_SMALL_JSON:
        raise Refusal(f"{label}体积超限: {path}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Refusal(f"{label}不可读: {exc}") from exc


def _write_json(path: Path, doc) -> None:
    path = Path(path)
    if _is_link(path):
        raise StitchError(f"拒绝写入链接路径: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _ext(fmt: str) -> str:
    return "gpkg" if fmt == "gpkg" else f"{fmt}.zip"


def admin_layer_key(year: int, layer: str, fmt: str) -> str:
    return f"layers/{layer}/{year}/{fmt}/T{year}.{_ext(fmt)}"


def maritime_shared_key(fmt: str) -> str:
    return f"layers/maritime/{LOCKED_MARITIME}/{fmt}/maritime.{_ext(fmt)}"


def whole_export_key(year: int, fmt: str) -> str:
    return f"whole/{year}/{fmt}/T{year}.{_ext(fmt)}"


def whole_public_key(year: int, fmt: str) -> str:
    return f"downloads/T{year}.gpkg" if fmt == "gpkg" else f"annual-formats/{year}/{fmt}.zip"


def _safe_rel_key(key) -> str:
    if not isinstance(key, str) or not key or "\\" in key or ":" in key or key.startswith("/"):
        raise StitchError(f"输出键无效: {key!r}")
    parts = key.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise StitchError(f"输出键无效: {key!r}")
    return key


def _safe_resolve(root: Path, key: str) -> Path:
    _safe_rel_key(key)
    root = Path(root).resolve(strict=True)
    current = root
    for part in key.split("/"):
        current = current / part
        if _is_link(current):
            raise StitchError(f"对象路径不得为链接: {current}")
    resolved = current.resolve(strict=True)
    if resolved != current or root not in resolved.parents:
        raise StitchError(f"对象路径越界: {key}")
    if not resolved.is_file():
        raise StitchError(f"对象不是普通文件: {resolved}")
    return resolved


def _normalize_year(year: int) -> int:
    if type(year) is not int or year < FIRST_YEAR or year > LAST_YEAR:
        raise Refusal(f"year 必须是 {FIRST_YEAR}-{LAST_YEAR} 的整数")
    return year


def _binding_path_key(value):
    return os.path.normcase(os.path.abspath(os.path.expanduser(str(value))))


def _require_binding_pin(value, label, *, require_bytes=True):
    if not isinstance(value, dict):
        raise Refusal(f"{label} 必须是对象")
    path = value.get("path")
    sha = value.get("sha256")
    if not isinstance(path, str) or not path.strip():
        raise Refusal(f"{label} 缺少 path")
    if not Path(path).is_absolute():
        raise Refusal(f"{label} path 必须为绝对路径")
    if not isinstance(sha, str) or not HASH_RE.fullmatch(sha):
        raise Refusal(f"{label} sha256 无效")
    if require_bytes:
        if type(value.get("bytes")) is not int or value["bytes"] <= 0:
            raise Refusal(f"{label} bytes 无效")
    return path, sha


def _verified_file_sha256(path: Path, label: str) -> str:
    path = Path(path)
    try:
        info = path.lstat()
    except OSError as exc:
        raise Refusal(f"{label} 不可读: {exc}") from exc
    if _is_link(path) or not path.is_file():
        raise Refusal(f"{label} 必须是普通文件")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _verify_binding_pin_file(pin: dict, label: str, *, require_bytes=True):
    path = Path(pin["path"])
    try:
        info = path.lstat()
    except OSError as exc:
        raise Refusal(f"{label} 实际文件不存在或不可读: {exc}") from exc
    if _is_link(path) or not path.is_file():
        raise Refusal(f"{label} 实际文件必须是普通文件")
    if require_bytes and info.st_size != pin["bytes"]:
        raise Refusal(f"{label} 实际文件 bytes 不匹配")
    digest = _verified_file_sha256(path, label)
    if digest != pin["sha256"]:
        raise Refusal(f"{label} 实际文件 sha256 不匹配")


def _validate_selection_binding(year: int, raw: dict, normalized: dict, *,
                                required: bool = False,
                                top_selection_manifest_sha256: str | None = None,
                                top_source_manifest_sha256: str | None = None,
                                verify_files: bool = False):
    markers = ("bindingRequired", "selectionSha256", "selectionBinding")
    present = [marker for marker in markers if marker in raw]
    if not present:
        if required:
            raise Refusal(
                f"{year} 年 selection manifest 记录缺少整组三标志 "
                "(bindingRequired/selectionSha256/selectionBinding)；拒绝回退旧模式")
        return None
    if len(present) != len(markers):
        raise Refusal(
            f"{year} 年 selection binding 三标志不完整: 缺少 "
            + ",".join(marker for marker in markers if marker not in raw))
    if raw.get("bindingRequired") is not True:
        raise Refusal(f"{year} 年 selection binding 缺少 bindingRequired=true")
    selection_sha = raw.get("selectionSha256")
    if not isinstance(selection_sha, str) or not HASH_RE.fullmatch(selection_sha):
        raise Refusal(f"{year} 年 selectionSha256 无效或缺失")
    binding = raw.get("selectionBinding")
    if not isinstance(binding, dict):
        raise Refusal(f"{year} 年 selectionBinding 缺失")
    if binding.get("schema") != SELECTION_BINDING_SCHEMA:
        raise Refusal(f"{year} 年 selectionBinding schema 无效")
    if binding.get("year") != year:
        raise Refusal(f"{year} 年 selectionBinding 年份不一致")
    selection = binding.get("selection")
    if not isinstance(selection, dict):
        raise Refusal(f"{year} 年 selectionBinding.selection 缺失")
    if selection.get("manifestSha256") != selection_sha:
        raise Refusal(f"{year} 年 selectionBinding selection SHA 与顶层不一致")
    if (top_selection_manifest_sha256 is not None and
            selection_sha != top_selection_manifest_sha256):
        raise Refusal(f"{year} 年 selectionSha256 与 manifest 顶层 selectionManifestSha256 不一致")
    if selection.get("year") != year or not isinstance(selection.get("selectionId"), str) \
            or not selection["selectionId"].strip():
        raise Refusal(f"{year} 年 selectionBinding.selection 元数据无效")
    if not isinstance(selection.get("sourceManifestSha256"), str) \
            or not HASH_RE.fullmatch(selection["sourceManifestSha256"]):
        raise Refusal(f"{year} 年 selectionBinding sourceManifestSha256 无效")
    if (top_source_manifest_sha256 is not None and
            selection["sourceManifestSha256"] != top_source_manifest_sha256):
        raise Refusal(f"{year} 年 binding sourceManifestSha256 与 manifest 顶层 sourceManifestSha256 不一致")
    raw_preimage = binding.get("rawPreimage")
    raw_path, raw_sha = _require_binding_pin(raw_preimage, f"{year} 年 rawPreimage")
    raw_base = raw_preimage.get("baseVersion")
    raw_label = raw_preimage.get("sourceLabel")
    if raw_base not in ("R1", "R2") or raw_label not in (raw_base, f"{raw_base}+NLD"):
        raise Refusal(f"{year} 年 rawPreimage 版本标记无效")
    effective = binding.get("effectiveSource")
    eff_path, eff_sha = _require_binding_pin(effective, f"{year} 年 effectiveSource")
    eff_base = effective.get("baseVersion")
    eff_label = effective.get("sourceLabel")
    if eff_base not in ("R1", "R2") or eff_label not in (eff_base, f"{eff_base}+NLD"):
        raise Refusal(f"{year} 年 effectiveSource 版本标记无效")
    derived = binding.get("derived")
    der_path, der_sha = _require_binding_pin(derived, f"{year} 年 selectionBinding.derived")
    # Effective record top-level fields must equal effectiveSource and derived pins.
    if (_binding_path_key(normalized["path"]) != _binding_path_key(eff_path) or
            normalized["bytes"] != effective["bytes"] or
            normalized["sha256"] != eff_sha or
            normalized["baseVersion"] != eff_base or
            normalized["sourceLabel"] != eff_label):
        raise Refusal(f"{year} 年 clean source record 与 effectiveSource 绑定不一致（raw/effective 混淆）")
    if (_binding_path_key(der_path) != _binding_path_key(eff_path) or
            derived.get("bytes") != effective["bytes"] or der_sha != eff_sha):
        raise Refusal(f"{year} 年 derived pin 与 effectiveSource 不一致")
    if _binding_path_key(raw_path) == _binding_path_key(eff_path) or raw_sha == eff_sha:
        raise Refusal(f"{year} 年 rawPreimage 与 effectiveSource 混同（必须保留独立 raw 前像与派生后像）")
    chain_pins_to_verify = []
    parent_chain = binding.get("parentChain")
    if parent_chain is not None:
        if not isinstance(parent_chain, list) or not parent_chain or len(parent_chain) > 8:
            raise Refusal(f"{year} 年 selectionBinding.parentChain 必须是非空步骤列表（最多 8 步）")
        seen_paths = {_binding_path_key(raw_path), _binding_path_key(eff_path)}
        seen_shas = {raw_sha, eff_sha}
        for index, step in enumerate(parent_chain):
            label = f"{year} 年 selectionBinding.parentChain[{index}]"
            if (not isinstance(step, dict)
                    or set(step) != {"path", "bytes", "sha256",
                                     "verification_receipt", "independent_acceptance"}):
                raise Refusal(f"{label} 必须仅含 path/bytes/sha256/verification_receipt/independent_acceptance")
            step_path, step_sha = _require_binding_pin(step, label)
            if _binding_path_key(step_path) in seen_paths or step_sha in seen_shas:
                raise Refusal(f"{label} 路径/SHA 重复或不能等于前像/最终有效源（禁止将 former parent 直接作为公开最终源）")
            step_verification = step.get("verification_receipt")
            step_acceptance = step.get("independent_acceptance")
            _require_binding_pin(step_verification, f"{label} verification_receipt", require_bytes=False)
            _require_binding_pin(step_acceptance, f"{label} independent_acceptance", require_bytes=False)
            chain_pins_to_verify.append((step, step_verification, step_acceptance, label))
            seen_paths.add(_binding_path_key(step_path))
            seen_shas.add(step_sha)
    approval = binding.get("approval")
    if not isinstance(approval, dict):
        raise Refusal(f"{year} 年 selectionBinding.approval 缺失")
    verification_pin = approval.get("verificationReceipt")
    acceptance_pin = approval.get("independentAcceptance")
    _require_binding_pin(verification_pin,
                         f"{year} 年 approval.verificationReceipt", require_bytes=False)
    _require_binding_pin(acceptance_pin,
                         f"{year} 年 approval.independentAcceptance", require_bytes=False)
    admission = binding.get("admission")
    if admission is not None:
        _require_binding_pin(admission, f"{year} 年 selectionBinding.admission", require_bytes=False)
    if verify_files:
        _verify_binding_pin_file(raw_preimage, f"{year} 年 rawPreimage")
        _verify_binding_pin_file(effective, f"{year} 年 effectiveSource")
        if _binding_path_key(der_path) != _binding_path_key(eff_path):
            _verify_binding_pin_file(derived, f"{year} 年 derived")
        _verify_binding_pin_file(verification_pin,
                                 f"{year} 年 approval.verificationReceipt", require_bytes=False)
        _verify_binding_pin_file(acceptance_pin,
                                 f"{year} 年 approval.independentAcceptance", require_bytes=False)
        if admission is not None:
            _verify_binding_pin_file(admission, f"{year} 年 admission", require_bytes=False)
        for step, step_verification, step_acceptance, label in chain_pins_to_verify:
            _verify_binding_pin_file(step, f"{label} 实际文件")
            _verify_binding_pin_file(step_verification, f"{label} verification_receipt", require_bytes=False)
            _verify_binding_pin_file(step_acceptance, f"{label} independent_acceptance", require_bytes=False)
    return binding


def _normalize_source_record(year: int, raw, *, require_selection_binding: bool = False,
                             top_selection_manifest_sha256: str | None = None,
                             top_source_manifest_sha256: str | None = None,
                             verify_files: bool = False) -> dict:
    _normalize_year(year)
    if not isinstance(raw, dict):
        raise Refusal(f"{year} 年 clean source 记录必须是对象")
    path = raw.get("path") if isinstance(raw.get("path"), str) else raw.get("file")
    size = raw.get("bytes")
    sha = raw.get("sha256")
    base = raw.get("baseVersion") if raw.get("baseVersion") is not None else raw.get("base_version")
    label = raw.get("sourceLabel") if raw.get("sourceLabel") is not None else raw.get("source_label")
    if label is None:
        label = base
    license_text = raw.get("license")
    public_eligible = raw.get("publicEligible", raw.get("public_eligible"))
    if not isinstance(path, str) or not path.strip():
        raise Refusal(f"{year} 年 clean source 缺少路径")
    if not Path(path).is_absolute():
        raise Refusal(f"{year} 年 clean source 路径必须为绝对路径: {path}")
    if type(size) is not int or size <= 0:
        raise Refusal(f"{year} 年 clean source bytes 无效")
    if not isinstance(sha, str) or not HASH_RE.fullmatch(sha):
        raise Refusal(f"{year} 年 clean source sha256 无效")
    if label not in SOURCE_LABELS and not (
            label == TEAM_REVISED_VERSION and year in TEAM_REVISED_YEARS):
        raise Refusal(f"{year} 年 clean source 版本标记无效: {label!r}")
    if base is None:
        base = label.split("+")[0]
    if label == TEAM_REVISED_VERSION:
        if year not in TEAM_REVISED_YEARS:
            raise Refusal(f"{year} 年不允许绑定团队修订 clean source（仅 1999）")
        if base != label:
            raise Refusal(f"{year} 年 clean source 版本标记与 baseVersion 不一致")
    else:
        if base not in ("R1", "R2"):
            raise Refusal(f"{year} 年 clean source baseVersion 无效: {base!r}")
        if label != base and label != f"{base}+NLD":
            raise Refusal(f"{year} 年 clean source 版本标记与 baseVersion 不一致")
        if label in ("R2", "R2+NLD") and year not in R2_YEARS:
            raise Refusal(f"{year} 年不允许绑定 R2 clean source（仅 1995-1999）")
        if label.endswith("+NLD") and year not in NLD_YEARS:
            raise Refusal(f"{year} 年不允许绑定 NLD clean source（仅 2011-2026）")
    if not isinstance(license_text, str) or not license_text.strip():
        raise Refusal(f"{year} 年 clean source 必须显式提供 license")
    if type(public_eligible) is not bool:
        raise Refusal(f"{year} 年 clean source 必须显式提供 publicEligible 布尔值")
    result = {
        "year": year,
        "path": path,
        "bytes": size,
        "sha256": sha,
        "baseVersion": base,
        "sourceLabel": label,
        "license": license_text.strip(),
        "publicEligible": public_eligible,
    }
    binding = _validate_selection_binding(
        year, raw, result, required=require_selection_binding,
        top_selection_manifest_sha256=top_selection_manifest_sha256,
        top_source_manifest_sha256=top_source_manifest_sha256,
        verify_files=verify_files)
    if binding is not None:
        result["bindingRequired"] = True
        result["selectionSha256"] = raw["selectionSha256"]
        result["selectionBinding"] = binding
    return result


def load_source_manifest(path: Path, year: int, *, selection_mode: bool = False,
                         expected_source_manifest_sha256: str | None = None,
                         expected_selection_manifest_sha256: str | None = None,
                         verify_binding_files: bool = False) -> dict:
    path = Path(path)
    doc = _read_small_json(path, "clean source manifest")
    if not isinstance(doc, dict):
        raise Refusal("clean source manifest 必须是对象")
    manifest_sha = None

    def manifest_file_sha():
        nonlocal manifest_sha
        if manifest_sha is None:
            manifest_sha = _verified_file_sha256(path, "clean source manifest")
        return manifest_sha

    for value, label in (
        (expected_source_manifest_sha256, "expected_source_manifest_sha256"),
        (expected_selection_manifest_sha256, "expected_selection_manifest_sha256"),
    ):
        if value is not None and (not isinstance(value, str) or not HASH_RE.fullmatch(value)):
            raise Refusal(f"{label} 无效")
    table = doc.get("years") if isinstance(doc.get("years"), dict) else doc.get("sources")
    if not isinstance(table, dict):
        raise Refusal("clean source manifest 缺少 years/sources 映射")
    if str(year) not in table:
        raise Refusal(f"clean source manifest 缺少 {year} 年绑定")
    raw_year = table[str(year)]
    top_state = any(key in doc for key in
                    ("manifestKind", "selectionManifestSha256", "sourceManifestSha256"))
    year_markers = (
        isinstance(raw_year, dict) and any(
            key in raw_year for key in ("bindingRequired", "selectionSha256", "selectionBinding")))
    selection_like = bool(top_state or year_markers)
    if selection_mode:
        if expected_source_manifest_sha256 is None or expected_selection_manifest_sha256 is None:
            raise Refusal("selection mode 需要同时提供 --source-manifest-sha256 与 --selection-manifest-sha256")
        if not selection_like:
            raise Refusal("--selection-mode 只能用于带 selection 标记的 manifest；旧无标记 clean-source 不支持")
        if manifest_file_sha() != expected_source_manifest_sha256:
            raise Refusal("source-manifest 文件 raw SHA-256 与注入可信 pin 不匹配")
    elif selection_like:
        raise Refusal(
            "manifest 检测到顶层或逐年 selection 标记；必须显式提供 --selection-mode 及外部 "
            "--source-manifest-sha256/--selection-manifest-sha256；拒绝无旗标模式")
    else:
        if expected_source_manifest_sha256 is not None or expected_selection_manifest_sha256 is not None:
            raise Refusal("旧 clean-source manifest 不含 selection 标记，不应注入 selection 外部 pin")
    top_selection = None
    top_source = None
    require_binding = False
    if selection_mode:
        if not top_state:
            raise Refusal("selection manifest 顶层缺少 selection state/manifestKind")
        if doc.get("manifestKind") != EFFECTIVE_CLEAN_MANIFEST_KIND:
            raise Refusal("selection manifest 必须显式声明 manifestKind=" + EFFECTIVE_CLEAN_MANIFEST_KIND)
        top_selection = doc.get("selectionManifestSha256")
        top_source = doc.get("sourceManifestSha256")
        if not isinstance(top_selection, str) or not HASH_RE.fullmatch(top_selection):
            raise Refusal("selection manifest 顶层 selectionManifestSha256 无效或缺失")
        if not isinstance(top_source, str) or not HASH_RE.fullmatch(top_source):
            raise Refusal("selection manifest 顶层 sourceManifestSha256 无效或缺失")
        if top_selection != expected_selection_manifest_sha256:
            raise Refusal("selection manifest 顶层 selectionManifestSha256 与注入可信 pin 不匹配")
        require_binding = True
    return _normalize_source_record(
        year, raw_year, require_selection_binding=require_binding,
        top_selection_manifest_sha256=top_selection,
        top_source_manifest_sha256=top_source,
        verify_files=verify_binding_files)


def _first_existing(paths):
    for path in paths:
        if path is not None:
            p = Path(path)
            if p.is_file():
                return p
    return None


def _resolve_roots(exporter_root, derived_root, whole_root, shared_root):
    er = Path(exporter_root).resolve(strict=True) if exporter_root else None
    if er is not None and _is_link(er):
        raise StitchError("exporter-root 不得为链接")
    if derived_root is None and er is not None:
        candidate = er / "derived-admin-out"
        derived_root = candidate if candidate.is_dir() else er
    if whole_root is None and er is not None:
        candidate = er / "four-layer-out"
        whole_root = candidate if candidate.is_dir() else er
    if shared_root is None:
        candidates = []
        if er is not None:
            candidates.extend([er / "shared", er.parent / "shared", er])
        if whole_root is not None:
            candidates.append(Path(whole_root))
        shared_root = next((item for item in candidates if Path(item).is_dir()), None)
    if derived_root is None or whole_root is None or shared_root is None:
        raise Refusal("缺少 exporter 目录：需要 --exporter-root 或 --derived-root/--whole-root/--shared-root")
    return Path(derived_root), Path(whole_root), Path(shared_root), er


def _export_manifests(derived_root: Path, whole_root: Path, exporter_root):
    candidates_d = [derived_root / "public-manifest.json"]
    candidates_w = [whole_root / "public-manifest.json"]
    if exporter_root is not None:
        candidates_d.append(Path(exporter_root) / "derived-admin-out" / "public-manifest.json")
        candidates_w.append(Path(exporter_root) / "four-layer-out" / "public-manifest.json")
        candidates_w.append(Path(exporter_root) / "public-manifest.json")
    derived_path = _first_existing(candidates_d)
    whole_path = _first_existing(candidates_w)
    if derived_path is None:
        raise Refusal(f"缺少 derived public-manifest.json: {derived_root}")
    if whole_path is None:
        raise Refusal(f"缺少 four-layer public-manifest.json: {whole_root}")
    return (
        _read_small_json(derived_path, "derived public-manifest"),
        _read_small_json(whole_path, "four-layer public-manifest"),
        derived_path,
        whole_path,
    )


def _provenance_gate(derived_doc, whole_doc, year: int, source_record, synthetic: bool) -> dict:
    if isinstance(source_record, dict):
        _validate_selection_binding(year, source_record, source_record, verify_files=True)
    for label, doc in (("derived", derived_doc), ("four-layer", whole_doc)):
        if not isinstance(doc, dict) or type(doc.get("year")) is not int or doc["year"] != year:
            raise Refusal(f"{label} manifest 缺失或年份不等于选年 {year}")
        if type(doc.get("syntheticFixture", False)) is not bool:
            raise Refusal(f"{label} manifest syntheticFixture 字段无效")
    if synthetic:
        for label, doc in (("derived", derived_doc), ("four-layer", whole_doc)):
            if doc.get("syntheticFixture") is not True or doc.get("license") != "synthetic-fixture-test-only":
                raise Refusal(f"{label} manifest 不是显式 synthetic fixture，拒绝 synthetic-smoke")
        return {"mode": "synthetic-fixture-only", "publicEligible": False,
                "license": "synthetic-fixture-test-only", "previewOnly": True}
    if source_record is None:
        raise Refusal("真实 stitch 必须提供 clean source manifest 绑定选年")
    if not source_record.get("publicEligible"):
        raise Refusal("clean source 未标记 publicEligible=true，拒绝真实公用产出")
    provs = []
    for label, doc in (("derived", derived_doc), ("four-layer", whole_doc)):
        if doc.get("syntheticFixture") is True:
            raise Refusal(f"{label} manifest 为 synthetic fixture，不能进入真实公用产出")
        if doc.get("previewOnly") is not False:
            raise Refusal(f"{label} manifest previewOnly 不是 false（研究预览/未授权不可进入公用）")
        prov = doc.get("sourceProvenance")
        if not isinstance(prov, dict) or prov.get("kind") != "real-effective-source":
            raise Refusal(f"{label} manifest 不是 real-effective-source provenance")
        if prov.get("verified") is not True or prov.get("publicEligible") is not True:
            raise Refusal(f"{label} manifest sourceProvenance 未 verified/publicEligible")
        auth = prov.get("authorization")
        if not isinstance(auth, dict) or auth.get("authorized") is not True or auth.get("publicEligible") is not True:
            raise Refusal(f"{label} manifest 缺少已授权 authorization")
        if doc.get("license") != source_record["license"] or prov.get("license") != source_record["license"]:
            raise Refusal(f"{label} manifest license 与 clean source manifest 不一致")
        prov_label = prov.get("sourceLabel") or prov.get("sourceVersion")
        checks = [
            (prov.get("year"), year, "year"),
            (prov_label, source_record["sourceLabel"], "sourceLabel"),
            (prov.get("effectiveSourceSha256"), source_record["sha256"], "effectiveSourceSha256"),
            (prov.get("effectiveSourceBytes"), source_record["bytes"], "effectiveSourceBytes"),
        ]
        if source_record.get("baseVersion"):
            checks.append((prov.get("baseVersion"), source_record["baseVersion"], "baseVersion"))
        for actual, expected, name in checks:
            if actual != expected:
                raise Refusal(f"{label} manifest {name} 与 clean source 绑定不一致")
        provs.append(prov)
    if provs[0] != provs[1]:
        raise Refusal("derived 与 four-layer manifest sourceProvenance 不一致")
    return {"mode": "real-effective-source", "publicEligible": True,
            "license": source_record["license"], "previewOnly": False}


def _meta_from_manifest(meta, expected_key: str, label: str) -> dict:
    if not isinstance(meta, dict):
        raise StitchError(f"{label} 对象元数据无效")
    key, size, sha = meta.get("key"), meta.get("bytes"), meta.get("sha256")
    if key != expected_key:
        raise StitchError(f"{label} 对象键不是 canonical key: {key!r} != {expected_key!r}")
    if type(size) is not int or size <= 0:
        raise StitchError(f"{label} bytes 无效")
    if not isinstance(sha, str) or not HASH_RE.fullmatch(sha):
        raise StitchError(f"{label} sha256 无效")
    return {"key": key, "bytes": size, "sha256": sha}


SHARED_MANIFEST_SCHEMA = "ctamap.maritime-release-zips-successor.v2"
SHARED_WECHAT_LINE = "请关注公众号锐多宝"
SHARED_LOCKED_GPKG_SHA = "bea2930ef9e37b2485b213fa60375c30290d9d7c86bede4944fce917bd745ec5"
SHARED_ZIP_FORMATS = ("shp", "kml", "geojson")
SHARED_LOCKED_GPKG_BYTES = 106496


def _shared_manifest_payload(doc):
    return {
        "schema": "ctamap.maritime-release-zips.objects.v2",
        "sourceMaterialVersion": doc.get("sourceMaterialVersion"),
        "sourceObjectManifestSha256": doc.get("sourceObjectManifestSha256"),
        "sourceGpkgSha256": doc.get("sourceGpkgSha256"),
        "sourceGpkgBytes": doc.get("sourceGpkgBytes"),
        "source": doc.get("source"),
        "declaration": doc.get("declaration"),
        "geometry": doc.get("geometry"),
        "allYearsShared": doc.get("allYearsShared"),
        "originalMembers": doc.get("originalMembers"),
        "attachments": doc.get("attachments"),
        "formats": doc.get("formats"),
    }


def shared_manifest_public_block(doc):
    return {
        "schema": SHARED_MANIFEST_SCHEMA,
        "releaseVersion": doc.get("releaseVersion"),
        "releaseObjectManifestSha256": doc.get("releaseObjectManifestSha256"),
        "sourceMaterialVersion": doc.get("sourceMaterialVersion"),
        "sourceObjectManifestSha256": doc.get("sourceObjectManifestSha256"),
        "sourceGpkgSha256": doc.get("sourceGpkgSha256"),
        "sourceGpkgBytes": doc.get("sourceGpkgBytes"),
        "source": doc.get("source"),
        "declaration": doc.get("declaration"),
        "geometry": doc.get("geometry"),
        "allYearsShared": doc.get("allYearsShared"),
        "attachments": doc.get("attachments"),
    }


def load_shared_manifest_record(manifest_path, expected_sha256):
    manifest_path = Path(manifest_path)
    if not manifest_path.is_file():
        raise ValueError("shared maritime manifest missing")
    if not isinstance(expected_sha256, str) or not HASH_RE.fullmatch(expected_sha256):
        raise ValueError("shared maritime manifest sha invalid")
    actual_sha = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    if actual_sha != expected_sha256:
        raise ValueError("shared maritime manifest sha mismatch")
    try:
        doc = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"shared maritime manifest unreadable: {exc}") from exc
    if not isinstance(doc, dict) or doc.get("schema") != SHARED_MANIFEST_SCHEMA:
        raise ValueError("shared maritime manifest schema invalid")
    if doc.get("sourceMaterialVersion") != LOCKED_MARITIME:
        raise ValueError("shared manifest sourceMaterialVersion mismatch")
    if doc.get("sourceObjectManifestSha256") != LOCKED_MARITIME_OBJECT_MANIFEST:
        raise ValueError("shared manifest sourceObjectManifestSha256 mismatch")
    if (doc.get("sourceGpkgSha256") != SHARED_LOCKED_GPKG_SHA
            or doc.get("sourceGpkgBytes") != SHARED_LOCKED_GPKG_BYTES):
        raise ValueError("shared manifest original GPKG pin mismatch")
    geometry = doc.get("geometry")
    if geometry != {"featureCount": 10, "vertexCount": 199, "gpkgUnchanged": True}:
        raise ValueError("shared manifest geometry 10/199 invalid")
    if doc.get("allYearsShared") is not True:
        raise ValueError("shared manifest allYearsShared invalid")
    source = doc.get("source")
    if not isinstance(source, dict):
        raise ValueError("shared manifest source declaration invalid")
    for key in ("dataset", "file", "sha256", "license", "attributionSha256", "officialReviewStatus"):
        if not isinstance(source.get(key), str) or not source[key].strip():
            raise ValueError(f"shared manifest source.{key} missing")
    if not HASH_RE.fullmatch(source["sha256"]) or source["sha256"] != LOCKED_MARITIME_SOURCE:
        raise ValueError("shared manifest source sha mismatch")
    if not HASH_RE.fullmatch(source["attributionSha256"]):
        raise ValueError("shared manifest attribution sha invalid")
    declaration = doc.get("declaration")
    if (not isinstance(declaration, dict) or declaration.get("researchReference") is not True
            or declaration.get("wechatText") != SHARED_WECHAT_LINE
            or declaration.get("preserveOriginalFormatReadme") is not True
            or declaration.get("attachmentsIncludeSource") is not True):
        raise ValueError("shared manifest declaration invalid")
    payload = _shared_manifest_payload(doc)
    rec_sha = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True,
                                        separators=(",", ":")).encode("utf-8")).hexdigest()
    if rec_sha != doc.get("releaseObjectManifestSha256"):
        raise ValueError("shared manifest releaseObjectManifestSha256 mismatch")
    release_version = doc.get("releaseVersion")
    if not isinstance(release_version, str) or release_version != "maritime-publiczip-v1-" + rec_sha[:12]:
        raise ValueError("shared manifest releaseVersion immutable key version mismatch")
    if not isinstance(doc.get("attachments"), list) or not doc["attachments"]:
        raise ValueError("shared manifest attachments missing")
    attachments = {}
    for item in doc["attachments"]:
        if not isinstance(item, dict) or set(item) != {"arcname", "bytes", "sha256"}:
            raise ValueError("shared manifest attachment entry invalid")
        arc = item["arcname"]
        if not isinstance(arc, str) or not arc or "/" in arc or "\\" in arc or arc in attachments:
            raise ValueError("shared manifest attachment arcname invalid")
        if type(item["bytes"]) is not int or item["bytes"] <= 0 or not isinstance(item["sha256"], str) or not HASH_RE.fullmatch(item["sha256"]):
            raise ValueError("shared manifest attachment pin invalid")
        attachments[arc] = item
    if set(attachments) != {"CITATION.txt", "README.txt"}:
        raise ValueError("shared manifest attachments must be CITATION.txt and README.txt")
    original_members = doc.get("originalMembers")
    formats = doc.get("formats")
    if not isinstance(original_members, dict) or set(original_members) != set(SHARED_ZIP_FORMATS):
        raise ValueError("shared manifest originalMembers missing")
    if not isinstance(formats, dict) or set(formats) != set(SHARED_ZIP_FORMATS):
        raise ValueError("shared manifest formats missing")
    root = manifest_path.parent
    for fmt in SHARED_ZIP_FORMATS:
        pin = formats[fmt]
        if not isinstance(pin, dict) or set(pin) != {"key", "bytes", "sha256"}:
            raise ValueError(f"shared manifest format pin invalid: {fmt}")
        expected_key = f"objects/{fmt}/maritime.{fmt}.zip"
        if pin["key"] != expected_key:
            raise ValueError(f"shared manifest format key version/name invalid: {fmt}")
        if type(pin["bytes"]) is not int or pin["bytes"] <= 0 or not isinstance(pin["sha256"], str) or not HASH_RE.fullmatch(pin["sha256"]):
            raise ValueError(f"shared manifest format pin invalid: {fmt}")
        release_path = root / expected_key
        if not release_path.is_file() or release_path.stat().st_size != pin["bytes"] or hashlib.sha256(release_path.read_bytes()).hexdigest() != pin["sha256"]:
            raise ValueError(f"shared manifest release zip file mismatch: {fmt}")
        members_list = original_members[fmt]
        if not isinstance(members_list, list) or not members_list:
            raise ValueError(f"shared manifest originalMembers invalid: {fmt}")
        member_pins = {}
        for m in members_list:
            if not isinstance(m, dict) or set(m) != {"name", "bytes", "sha256"}:
                raise ValueError(f"shared manifest original member pin invalid: {fmt}")
            name = m["name"]
            if not isinstance(name, str) or not name or "/" in name or "\\" in name or name in member_pins:
                raise ValueError(f"shared manifest original member name invalid: {fmt}")
            if type(m["bytes"]) is not int or m["bytes"] <= 0 or not isinstance(m["sha256"], str) or not HASH_RE.fullmatch(m["sha256"]):
                raise ValueError(f"shared manifest original member pin invalid: {fmt}")
            member_pins[name] = m
        if "ATTRIBUTION.txt" not in member_pins or member_pins["ATTRIBUTION.txt"]["sha256"] != source["attributionSha256"]:
            raise ValueError(f"shared manifest attribution member pin mismatch: {fmt}")
        expected_exts = {"shp": (".shp", ".shx", ".dbf", ".prj", ".cpg"),
                         "kml": (".kml",), "geojson": (".geojson",)}[fmt]
        for ext in expected_exts:
            if not any(name.lower().endswith(ext) for name in member_pins):
                raise ValueError(f"shared manifest original geometry member missing: {fmt}/{ext}")
        with zipfile.ZipFile(release_path) as archive:
            infos = archive.infolist()
            names = [info.filename for info in infos]
            if len(names) != len(set(names)):
                raise ValueError(f"shared release zip has duplicate members: {fmt}")
            expected_names = set(member_pins) | set(attachments)
            if set(names) != expected_names:
                raise ValueError(f"shared release zip member set mismatch: {fmt}")
            for name, m in member_pins.items():
                data = archive.read(name)
                if len(data) != m["bytes"] or hashlib.sha256(data).hexdigest() != m["sha256"]:
                    raise ValueError(f"shared release zip original member mismatch: {fmt}/{name}")
            for arc, a_pin in attachments.items():
                data = archive.read(arc)
                if len(data) != a_pin["bytes"] or hashlib.sha256(data).hexdigest() != a_pin["sha256"]:
                    raise ValueError(f"shared release zip attachment pin mismatch: {fmt}/{arc}")
                try:
                    archive.read(arc).decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise ValueError(f"shared release zip attachment not UTF-8: {fmt}/{arc}") from exc
    # Wechat exact line must appear in both attachments in each release zip (all formats share exact text).
    with zipfile.ZipFile(root / formats["shp"]["key"]) as archive:
        for arc in ("CITATION.txt", "README.txt"):
            text = archive.read(arc).decode("utf-8")
            if SHARED_WECHAT_LINE not in text.splitlines():
                raise ValueError(f"shared release attachment missing exact wechat line: {arc}")
    return {"doc": doc, "root": root, "path": manifest_path, "sha256": actual_sha,
            "publicBlock": shared_manifest_public_block(doc)}



def _collect_export_objects(derived_doc, whole_doc, year: int, shared_manifest_record=None):
    derived_layers = derived_doc.get("layers")
    if not isinstance(derived_layers, dict) or set(derived_layers) != set(ADMIN_LAYERS):
        raise StitchError("derived manifest 必须恰好包含 province/prefecture/county 三层")
    whole = whole_doc.get("whole")
    if not isinstance(whole, dict):
        raise StitchError("four-layer manifest 缺少 whole 无 layer 包描述")
    whole_formats = whole.get("formats")
    if not isinstance(whole_formats, dict) or set(whole_formats) != set(PUBLIC_FORMATS):
        raise StitchError("four-layer whole 必须包含 gpkg/shp/kml/geojson 四格式")
    whole_objs = {}
    for fmt in PUBLIC_FORMATS:
        whole_objs[fmt] = _meta_from_manifest(
            whole_formats[fmt], whole_export_key(year, fmt), f"whole/{fmt}")
    layers_doc = whole_doc.get("layers")
    if not isinstance(layers_doc, dict) or "maritime" not in layers_doc:
        raise StitchError("four-layer manifest 缺少 maritime 图层")
    maritime = layers_doc["maritime"]
    if not isinstance(maritime, dict):
        raise StitchError("maritime 图层元数据无效")
    if maritime.get("materialVersion") != LOCKED_MARITIME:
        raise StitchError("共享十段线 materialVersion 不是锁定版本")
    if maritime.get("shared") is not True or maritime.get("temporal") != "shared-modern-reference":
        raise StitchError("共享十段线 shared/temporal 语义无效")
    if maritime.get("historicalUse") is not False:
        raise StitchError("共享十段线 historicalUse 必须为 false")
    maritime_source = maritime.get("sourceSha256")
    if maritime_source != LOCKED_MARITIME_SOURCE:
        raise StitchError("共享十段线 sourceSha256 不是锁定公用来源")
    maritime_formats = maritime.get("formats")
    if not isinstance(maritime_formats, dict) or set(maritime_formats) != set(PUBLIC_FORMATS):
        raise StitchError("maritime 必须包含四种格式")
    maritime_objs = {
        fmt: _meta_from_manifest(
            maritime_formats[fmt], maritime_shared_key(fmt), f"maritime/{fmt}")
        for fmt in PUBLIC_FORMATS
    }
    successor_block = maritime.get("downloadZipSuccessor")
    if shared_manifest_record is not None:
        if successor_block is None:
            raise StitchError("whole manifest missing downloadZipSuccessor for pinned shared manifest")
        if successor_block != shared_manifest_record["publicBlock"]:
            raise StitchError("downloadZipSuccessor block does not match pinned shared manifest")
        doc = shared_manifest_record["doc"]
        if (maritime_formats["gpkg"]["bytes"] != doc["sourceGpkgBytes"]
                or maritime_formats["gpkg"]["sha256"] != doc["sourceGpkgSha256"]):
            raise StitchError("maritime GPKG does not match shared manifest original GPKG pin")
        for fmt in ("shp", "kml", "geojson"):
            pin = doc["formats"][fmt]
            if (maritime_formats[fmt]["bytes"] != pin["bytes"]
                    or maritime_formats[fmt]["sha256"] != pin["sha256"]):
                raise StitchError(f"maritime release ZIP pin mismatch: {fmt}")
    elif successor_block is not None:
        raise StitchError("whole manifest declares downloadZipSuccessor but no explicit shared manifest pin was supplied")
    admin_layers = {}
    for layer in ADMIN_LAYERS:
        entry = derived_layers[layer]
        if not isinstance(entry, dict):
            raise StitchError(f"{layer} 图层元数据无效")
        material_version = entry.get("materialVersion") or entry.get("version")
        if not isinstance(material_version, str) or not VERSION_RE.fullmatch(material_version):
            raise StitchError(f"{layer} materialVersion 无效")
        source_sha = entry.get("sourceSha256")
        if not isinstance(source_sha, str) or not HASH_RE.fullmatch(source_sha):
            raise StitchError(f"{layer} sourceSha256 无效")
        formats = entry.get("formats")
        if not isinstance(formats, dict) or set(formats) != set(PUBLIC_FORMATS):
            raise StitchError(f"{layer} 必须包含四种格式")
        objects = {
            fmt: _meta_from_manifest(
                formats[fmt], admin_layer_key(year, layer, fmt), f"layers/{layer}/{fmt}")
            for fmt in PUBLIC_FORMATS
        }
        admin_layers[layer] = {
            "objects": objects,
            "sourceSha256": source_sha,
            "materialVersion": material_version,
            "geometryType": entry.get("geometryType") if isinstance(entry.get("geometryType"), str) else None,
            "sourceVersion": entry.get("sourceVersion") if isinstance(entry.get("sourceVersion"), str) else None,
        }
    return whole_objs, admin_layers, maritime_objs, maritime


def _make_layer_entry(objects, source_sha, material_version, *, geometry_type=None,
                      source_version=None, shared=False, temporal=None, historical_use=None,
                      label=None) -> dict:
    out = {
        "objects": objects,
        "sourceSha256": source_sha,
        "materialVersion": material_version,
    }
    if isinstance(label, str) and label:
        out["label"] = label
    if isinstance(geometry_type, str) and geometry_type:
        out["geometryType"] = geometry_type
    if isinstance(source_version, str) and source_version:
        out["sourceVersion"] = source_version
    if shared:
        out["shared"] = True
    if temporal is not None:
        out["temporal"] = temporal
    if historical_use is not None:
        out["historicalUse"] = historical_use
    return out


def build_index(year: int, whole_objs: dict, admin_layers: dict, maritime_objs: dict,
                maritime_meta: dict) -> dict:
    entry = {
        "year": year,
        "gpkg": {
            "key": whole_public_key(year, "gpkg"),
            "bytes": whole_objs["gpkg"]["bytes"],
            "sha256": whole_objs["gpkg"]["sha256"],
        },
        "formats": {
            fmt: {
                "key": whole_public_key(year, fmt),
                "bytes": whole_objs[fmt]["bytes"],
                "sha256": whole_objs[fmt]["sha256"],
            }
            for fmt in FORMATS
        },
        "layers": {},
    }
    for layer in ("province", "prefecture", "county"):
        meta = admin_layers[layer]
        entry["layers"][layer] = _make_layer_entry(
            meta["objects"], meta["sourceSha256"], meta["materialVersion"],
            geometry_type=meta.get("geometryType"), source_version=meta.get("sourceVersion"))
    entry["layers"]["maritime"] = _make_layer_entry(
        maritime_objs,
        maritime_meta.get("sourceSha256"),
        maritime_meta.get("materialVersion"),
        geometry_type=maritime_meta.get("geometryType"),
        source_version=maritime_meta.get("sourceVersion"),
        shared=True,
        temporal="shared-modern-reference",
        historical_use=False,
        label=maritime_meta.get("label"),
    )
    if isinstance(maritime_meta.get("downloadZipSuccessor"), dict):
        entry["layers"]["maritime"]["downloadZipSuccessor"] = maritime_meta["downloadZipSuccessor"]
    return {
        "schemaVersion": 1,
        "version": "native-annual",
        "precision": "native",
        "fields": list(FIELDS),
        "years": [entry],
    }


def validate_native_index(doc: dict, year: int) -> None:
    if not isinstance(doc, dict) or set(doc) != {"schemaVersion", "version", "precision", "fields", "years"}:
        raise StitchError("native-annual index 顶层结构无效")
    if doc["schemaVersion"] != 1 or doc["version"] != "native-annual" or doc["precision"] != "native":
        raise StitchError("native-annual index 版本/精度无效")
    if doc["fields"] != list(FIELDS):
        raise StitchError("native-annual index fields 无效")
    years = doc["years"]
    if not isinstance(years, list) or len(years) != 1:
        raise StitchError("单年生成器必须只写入一个年份")
    entry = years[0]
    if not isinstance(entry, dict) or set(entry) != {"year", "gpkg", "formats", "layers"} or entry["year"] != year:
        raise StitchError("native-annual index 年条目无效")
    if entry["gpkg"].get("key") != whole_public_key(year, "gpkg"):
        raise StitchError("无 layer 整年 GPKG 键不是 canonical key")
    if set(entry["formats"]) != set(FORMATS):
        raise StitchError("无 layer 整年格式集合无效")
    for fmt in FORMATS:
        if entry["formats"][fmt].get("key") != whole_public_key(year, fmt):
            raise StitchError(f"无 layer 整年 {fmt} 键不是 canonical key")
    layers = entry["layers"]
    if not isinstance(layers, dict) or set(layers) != set(LAYER_CODES):
        raise StitchError("layers 必须恰好为四个图层")
    for code in ADMIN_LAYERS:
        layer = layers[code]
        if set(layer["objects"]) != set(PUBLIC_FORMATS):
            raise StitchError(f"{code} 格式集合无效")
        for fmt in PUBLIC_FORMATS:
            if layer["objects"][fmt].get("key") != admin_layer_key(year, code, fmt):
                raise StitchError(f"{code}/{fmt} 键不是 canonical key")
            if layer.get("shared") is True:
                raise StitchError(f"行政图层 {code} 不得标记 shared")
    maritime = layers["maritime"]
    if maritime.get("materialVersion") != LOCKED_MARITIME or maritime.get("shared") is not True:
        raise StitchError("shared maritime 锁定版本/shared 无效")
    if maritime.get("temporal") != "shared-modern-reference" or maritime.get("historicalUse") is not False:
        raise StitchError("shared maritime 时间语义无效")
    if maritime.get("sourceSha256") != LOCKED_MARITIME_SOURCE:
        raise StitchError("shared maritime 来源 SHA 无效")
    if set(maritime["objects"]) != set(PUBLIC_FORMATS):
        raise StitchError("shared maritime 格式集合无效")
    for fmt in PUBLIC_FORMATS:
        if maritime["objects"][fmt].get("key") != maritime_shared_key(fmt):
            raise StitchError(f"maritime/{fmt} 键不是 canonical key")
    successor = maritime.get("downloadZipSuccessor")
    if successor is not None:
        if (not isinstance(successor, dict)
                or successor.get("schema") != "ctamap.maritime-release-zips-successor.v2"
                or not isinstance(successor.get("releaseVersion"), str)
                or not isinstance(successor.get("releaseObjectManifestSha256"), str)
                or successor.get("sourceMaterialVersion") != LOCKED_MARITIME
                or successor.get("sourceObjectManifestSha256") != LOCKED_MARITIME_OBJECT_MANIFEST
                or successor.get("geometry") != {"featureCount": 10, "vertexCount": 199, "gpkgUnchanged": True}
                or successor.get("allYearsShared") is not True):
            raise StitchError("native index maritime downloadZipSuccessor invalid")
        if (maritime["objects"]["gpkg"].get("sha256") != successor.get("sourceGpkgSha256")
                or maritime["objects"]["gpkg"].get("bytes") != successor.get("sourceGpkgBytes")):
            raise StitchError("native index maritime GPKG does not match downloadZipSuccessor original GPKG pin")


def _copy_verify_stream(src: Path, dst: Path, expected_bytes: int, expected_sha: str) -> int:
    src = _safe_resolve(src.parent, src.name) if src.parent.exists() else src
    if _is_link(src) or not src.is_file():
        raise StitchError(f"源对象不存在或不是普通文件: {src}")
    if src.stat().st_size != expected_bytes:
        raise StitchError(f"源对象大小与 manifest 不一致: {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    if _is_link(dst) or dst.exists():
        raise StitchError(f"目标对象已存在或为链接: {dst}")
    tmp = dst.with_name(f".{dst.name}.{uuid.uuid4().hex}.tmp")
    digest = hashlib.sha256()
    total = 0
    try:
        with src.open("rb") as source, tmp.open("xb") as target:
            for block in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(block)
                target.write(block)
                total += len(block)
            target.flush()
            os.fsync(target.fileno())
        if total != expected_bytes or digest.hexdigest() != expected_sha:
            raise StitchError(f"复制读出对象与 manifest SHA/大小不一致: {src}")
        os.replace(tmp, dst)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
    return total


def _hash_file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _link_verify_stream(src: Path, dst: Path, expected_bytes: int, expected_sha: str) -> int:
    """Hardlink one verified exporter object into the canonical tree (no data copy)."""
    src = _safe_resolve(src.parent, src.name) if src.parent.exists() else src
    if _is_link(src) or not src.is_file():
        raise StitchError(f"源对象不存在或不是普通文件: {src}")
    if src.stat().st_size != expected_bytes:
        raise StitchError(f"源对象大小与 manifest 不一致: {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    if _is_link(dst) or dst.exists():
        raise StitchError(f"目标对象已存在或为链接: {dst}")
    tmp = dst.with_name(f".{dst.name}.{uuid.uuid4().hex}.tmp")
    digest = hashlib.sha256()
    total = 0
    try:
        os.link(src, tmp)
        if not os.path.samefile(src, tmp):
            raise StitchError(f"硬链接未共享源 inode: {src}")
        with tmp.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
                total += len(block)
        if total != expected_bytes or digest.hexdigest() != expected_sha:
            raise StitchError(f"硬链接对象与 manifest SHA/大小不一致: {src}")
        os.replace(tmp, dst)
        if not os.path.samefile(src, dst):
            raise StitchError(f"硬链接目标未共享源 inode: {dst}")
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
    return total


def _materialize_tree(output_root: Path, year: int, derived_root: Path, whole_root: Path,
                      shared_root: Path, whole_objs: dict, admin_layers: dict,
                      maritime_objs: dict, maritime_meta: dict, index_doc: dict,
                      link_mode: str = "copy") -> dict:
    if link_mode not in ("copy", "hardlink"):
        raise StitchError(f"link_mode 无效: {link_mode!r}")
    materialize = _link_verify_stream if link_mode == "hardlink" else _copy_verify_stream
    output_abs = Path(output_root).resolve(strict=False)
    for label, source_root in (("derived", derived_root), ("whole", whole_root),
                               ("shared", shared_root)):
        source_abs = Path(source_root).resolve(strict=True)
        if (output_abs == source_abs or source_abs in output_abs.parents
                or output_abs in source_abs.parents):
            raise StitchError(f"{label} 源根与输出根不得交叠: {output_root}")
    if output_root.exists() or _is_link(output_root):
        raise FileExistsError(f"输出目录必须为全新的绝对路径: {output_root}")
    output_root = output_abs
    output_root.mkdir(parents=True)
    expected_files = {"index.json"}
    total_bytes = 0
    copied = []
    linked_sources = []
    def _link_token(path: Path):
        st = path.stat()
        return (st.st_size, st.st_mtime_ns, st.st_ino, st.st_dev)
    try:
        for fmt in PUBLIC_FORMATS:
            meta = whole_objs[fmt]
            src = _safe_resolve(whole_root, meta["key"])
            dst_key = whole_public_key(year, fmt)
            dst = output_root / dst_key
            token = _link_token(src) if link_mode == "hardlink" else None
            total_bytes += materialize(src, dst, meta["bytes"], meta["sha256"])
            expected_files.add(dst_key)
            copied.append({"key": dst_key, "sourceKey": meta["key"], "bytes": meta["bytes"], "sha256": meta["sha256"]})
            if link_mode == "hardlink":
                linked_sources.append((src, dst, meta, token))
        for layer in ADMIN_LAYERS:
            for fmt in PUBLIC_FORMATS:
                meta = admin_layers[layer]["objects"][fmt]
                src = _safe_resolve(derived_root, meta["key"])
                dst_key = admin_layer_key(year, layer, fmt)
                dst = output_root / dst_key
                token = _link_token(src) if link_mode == "hardlink" else None
                total_bytes += materialize(src, dst, meta["bytes"], meta["sha256"])
                expected_files.add(dst_key)
                copied.append({"key": dst_key, "sourceKey": meta["key"], "bytes": meta["bytes"], "sha256": meta["sha256"]})
                if link_mode == "hardlink":
                    linked_sources.append((src, dst, meta, token))
        for fmt in PUBLIC_FORMATS:
            meta = maritime_objs[fmt]
            src = _safe_resolve(shared_root, meta["key"])
            dst_key = maritime_shared_key(fmt)
            dst = output_root / dst_key
            token = _link_token(src) if link_mode == "hardlink" else None
            total_bytes += materialize(src, dst, meta["bytes"], meta["sha256"])
            expected_files.add(dst_key)
            copied.append({"key": dst_key, "sourceKey": meta["key"], "bytes": meta["bytes"], "sha256": meta["sha256"]})
            if link_mode == "hardlink":
                linked_sources.append((src, dst, meta, token))
        if link_mode == "hardlink":
            for src, dst, meta, token in linked_sources:
                if not os.path.samefile(src, dst):
                    raise StitchError(f"硬链接封存失败，源/目标不共享 inode: {dst}")
                if _link_token(src) != token or dst.stat().st_size != meta["bytes"]:
                    raise StitchError(f"硬链接源在封存期间发生变化: {src}")
                if _hash_file_sha256(dst) != meta["sha256"]:
                    raise StitchError(f"硬链接对象字节与 manifest 不一致: {dst}")
        validate_native_index(index_doc, year)
        _write_json(output_root / "index.json", index_doc)
        expected_files.add("index.json")
        actual_files = {
            path.relative_to(output_root).as_posix()
            for path in output_root.rglob("*") if path.is_file()
        }
        if actual_files != expected_files:
            raise StitchError(f"输出文件集合不符合白名单: mismatch={sorted(actual_files ^ expected_files)[:5]}")
        index_sha = hashlib.sha256((output_root / "index.json").read_bytes()).hexdigest()
        return {
            "outputRoot": str(output_root),
            "objectCount": len(copied),
            "totalBytes": total_bytes,
            "storageMode": link_mode,
            "linkedObjectCount": len(copied) if link_mode == "hardlink" else 0,
            "hardlinkSeal": ({
                "enabled": True,
                "objectCount": len(linked_sources),
                "sameInodeVerified": True,
                "sameBytesRehashed": True,
                "sourceReadOnlyRequired": True,
                "sourceRoots": [str(derived_root), str(whole_root), str(shared_root)],
                "overlapRejected": True,
                "crossDeviceFailureRemovesOutput": True,
                "rule": "hardlinked output shares inode with sealed exporter roots; after seal neither source nor output may be overwritten or truncated in place; only unlink/delete is safe",
            } if link_mode == "hardlink" else None),
            "indexSha256": index_sha,
            "files": sorted(expected_files),
            "copied": copied,
        }
    except Exception:
        shutil.rmtree(output_root, ignore_errors=True)
        raise


def stitch_exporter(year: int, source_record, derived_root, whole_root, shared_root,
                     exporter_root, output_root: Path, synthetic: bool = False,
                     receipt_path: Path | None = None, shared_manifest_record=None,
                     link_mode: str = "copy") -> dict:
    _normalize_year(year)
    derived_root, whole_root, shared_root, exporter_root = _resolve_roots(
        exporter_root, derived_root, whole_root, shared_root)
    derived_doc, whole_doc, derived_path, whole_path = _export_manifests(
        derived_root, whole_root, exporter_root)
    gate = _provenance_gate(derived_doc, whole_doc, year, source_record, synthetic)
    whole_objs, admin_layers, maritime_objs, maritime_meta = _collect_export_objects(
        derived_doc, whole_doc, year, shared_manifest_record=shared_manifest_record)
    index_doc = build_index(year, whole_objs, admin_layers, maritime_objs, maritime_meta)
    written = _materialize_tree(
        Path(output_root), year, derived_root, whole_root, shared_root,
        whole_objs, admin_layers, maritime_objs, maritime_meta, index_doc,
        link_mode=link_mode)
    receipt = {
        "schema": "ctamap.native-annual-year-generator.receipt.v1",
        "kind": "synthetic-fixture" if synthetic else "real-effective-source-stitch",
        "year": year,
        "syntheticFixture": bool(synthetic),
        "publicEligible": gate["publicEligible"],
        "license": gate["license"],
        "previewOnly": gate["previewOnly"],
        "releaseAllowed": bool(not synthetic and gate["publicEligible"] is True),
        "sourceBinding": source_record,
        "exporter": {
            "derivedRoot": str(derived_root),
            "wholeRoot": str(whole_root),
            "sharedRoot": str(shared_root),
            "derivedManifest": str(derived_path),
            "wholeManifest": str(whole_path),
        },
        "version": {
            "packageVersion": "native-annual",
            "schemaVersion": 1,
            "precision": "native",
            "maritimeMaterialVersion": LOCKED_MARITIME,
        },
        "result": written,
        "budget": {
            "syntheticFixtureBytes": written["totalBytes"],
            "measured_1955_output_bytes": MEASURED_1955_OUTPUT_BYTES,
            "recommended_real_peak_bytes": RECOMMENDED_REAL_PEAK_BYTES,
            "note": "real stitch copies exporter objects into canonical tree; budget includes exporter output + canonical output",
        },
    }
    if not synthetic:
        receipt["nativeEligibility"] = {
            "sourceLabel": source_record["sourceLabel"],
            "baseVersion": source_record["baseVersion"],
            "effectiveSourceSha256": source_record["sha256"],
            "publicEligible": True,
        }
    if receipt_path is not None:
        _write_json(Path(receipt_path), receipt)
    return receipt


def plan(year: int, source_manifest=None, exporter_root=None, derived_root=None,
         whole_root=None, shared_root=None, *, selection_mode=False,
         expected_source_manifest_sha256=None,
         expected_selection_manifest_sha256=None) -> dict:
    _normalize_year(year)
    source_record = (load_source_manifest(
        Path(source_manifest), year, selection_mode=selection_mode,
        expected_source_manifest_sha256=expected_source_manifest_sha256,
        expected_selection_manifest_sha256=expected_selection_manifest_sha256)
        if source_manifest else None)
    clean_source = None
    if source_record is not None:
        clean_source = {
            **source_record,
            "policy": "1995-1999 prefer R2; 2011-2026 NLD corrected allowed as +NLD; otherwise R1",
            "accepted": True,
        }
    exporter_check = None
    if exporter_root or derived_root or whole_root:
        try:
            d_root, w_root, s_root, e_root = _resolve_roots(
                exporter_root, derived_root, whole_root, shared_root)
            derived_doc, whole_doc, d_path, w_path = _export_manifests(
                d_root, w_root, e_root)
            prov = whole_doc.get("sourceProvenance") if isinstance(whole_doc, dict) else None
            exporter_check = {
                "derivedManifest": str(d_path),
                "wholeManifest": str(w_path),
                "year": whole_doc.get("year"),
                "previewOnly": whole_doc.get("previewOnly"),
                "syntheticFixture": whole_doc.get("syntheticFixture"),
                "license": whole_doc.get("license"),
                "publicEligible": prov.get("publicEligible") if isinstance(prov, dict) else None,
                "verified": prov.get("verified") if isinstance(prov, dict) else None,
                "wouldRefuseRealStitch": bool(
                    whole_doc.get("previewOnly") is not False or
                    not isinstance(prov, dict) or prov.get("publicEligible") is not True or
                    prov.get("verified") is not True),
            }
        except Exception as exc:  # noqa: BLE001
            exporter_check = {"error": f"{type(exc).__name__}: {exc}"}
    layout_files = 1 + 4 + (3 * 4) + 4
    return {
        "schema": "ctamap.native-annual-year-generator.plan.v1",
        "mode": "metadata-only",
        "year": year,
        "source": clean_source,
        "sourceManifest": str(source_manifest) if source_manifest else None,
        "upstreamReuse": UPSTREAM_ENTRY,
        "upstreamCommandsNotExecuted": {
            "legacy_no_layer_anchor": (
                f"{sys.executable} -I -B {UPSTREAM_ENTRY['legacy_builder']} "
                f"--years {year} --output <fresh-legacy-out> --work-dir <fresh-legacy-work>"
            ),
            "split_admin": (
                f"{sys.executable} -I -B {UPSTREAM_ENTRY['four_layer_exporter']} split-admin "
                f"--legacy-index <legacy-out>/index.json --year {year} "
                f"--output <fresh-derived-admin-out> --work-dir <fresh-derived-admin-work> "
                f"--legacy-root <legacy-out> --builder-receipt <legacy-work>/receipts/{year}.receipt.json "
                f"--admission-manifest <fresh-admission-manifest.json> "
                f"--raw-source {source_record['path'] if source_record else '<clean-source.gpkg>'} "
                f"--effective-source {source_record['path'] if source_record else '<clean-source.gpkg>'}"
                + (f" --approval-id <approved-id-for-{source_record['sourceLabel']}>" if source_record else "")
            ),
            "compose_four": (
                f"{sys.executable} -I -B {UPSTREAM_ENTRY['four_layer_exporter']} compose-four "
                f"--legacy-index <legacy-out>/index.json --year {year} "
                f"--derived-root <fresh-derived-admin-out> --maritime-metadata <public-maritime-metadata.json> "
                f"--maritime-root <public-maritime-objects-root> --shared-root <fresh-shared> "
                f"--output <fresh-four-layer-out> --work-dir <fresh-four-layer-work>"
            ),
            "canonical_stitch": (
                f"{sys.executable} -I -B {SCRIPT_PATH_TEXT} stitch --year {year} "
                f"--source-manifest {source_manifest if source_manifest else '<clean-source-manifest.json>'} "
                f"--exporter-root <exporter-output-root> --output <fresh-native-annual-out> "
                f"--receipt <fresh-receipt.json>"
                + (
                    f" --selection-mode"
                    f" --source-manifest-sha256 {expected_source_manifest_sha256}"
                    f" --selection-manifest-sha256 {expected_selection_manifest_sha256}"
                    if (selection_mode and source_record and
                        isinstance(source_record.get("selectionBinding"), dict))
                    else ""
                )
            ),
        },
        "note": "所有 upstream 命令仅为下一步审查模板，plan 不执行任何 GIS/大件读写；builder/exporter 与本入口同处 web-next/tools，stitch 兼容其 canonical 输出布局（derived-admin-out/four-layer-out/shared）",
        "outputLayout": {
            "index": "index.json",
            "fileCount": layout_files,
            "layers": ["province", "prefecture", "county", "maritime"],
            "formats": list(PUBLIC_FORMATS),
            "noLayerKeys": [
                whole_public_key(year, "gpkg"),
                *[whole_public_key(year, fmt) for fmt in FORMATS],
            ],
            "layerKeyPatterns": {
                "admin": f"layers/{{layer}}/{year}/{{fmt}}/T{year}.{{ext}}",
                "maritime": f"layers/maritime/{LOCKED_MARITIME}/{{fmt}}/maritime.{{ext}}",
            },
        },
        "exporterCheck": exporter_check,
        "budget": {
            "measured_1955_output_bytes": MEASURED_1955_OUTPUT_BYTES,
            "recommended_real_peak_bytes": RECOMMENDED_REAL_PEAK_BYTES,
            "note": "metadata-only reads no big objects; real stitch copies exporter outputs into canonical tree",
        },
        "version": {
            "packageVersion": "native-annual",
            "schemaVersion": 1,
            "precision": "native",
            "maritimeMaterialVersion": LOCKED_MARITIME,
            "maritimeSourceSha256": LOCKED_MARITIME_SOURCE,
            "maritimeObjectManifestSha256": LOCKED_MARITIME_OBJECT_MANIFEST,
        },
    }


def _sha_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def create_synthetic_export(root: Path, year: int = 2026) -> dict:
    root = Path(root)
    if root.exists():
        raise FileExistsError(f"synthetic fixture root 必须全新: {root}")
    export = root / "export"
    derived_root = export / "derived-admin-out"
    whole_root = export / "four-layer-out"
    shared_root = export / "shared"
    for directory in (derived_root, whole_root, shared_root):
        directory.mkdir(parents=True, exist_ok=True)
    source_sha = _sha_text(f"SYNTHETIC-SOURCE-{year}")

    def put_obj(base: Path, key: str, text: str) -> dict:
        path = base / key
        path.parent.mkdir(parents=True, exist_ok=True)
        data = text.encode("utf-8")
        path.write_bytes(data)
        return {"key": key, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}

    admin_layers = {}
    for layer in ADMIN_LAYERS:
        formats = {
            fmt: put_obj(derived_root, admin_layer_key(year, layer, fmt),
                         f"SYNTHETIC-ADMIN-{layer}-{year}-{fmt}")
            for fmt in PUBLIC_FORMATS
        }
        admin_layers[layer] = {
            "version": f"admin-layer-v1-synthetic-{layer}",
            "materialVersion": f"admin-layer-v1-synthetic-{layer}",
            "sourceSha256": source_sha,
            "geometryType": "MultiPolygon",
            "sourceVersion": "synthetic-fixture",
            "shared": False,
            "historicalUse": False,
            "temporal": "annual-snapshot",
            "license": "synthetic-fixture-test-only",
            "formats": formats,
        }
    whole_formats = {
        fmt: put_obj(whole_root, whole_export_key(year, fmt),
                     f"SYNTHETIC-WHOLE-{year}-{fmt}")
        for fmt in PUBLIC_FORMATS
    }
    maritime_formats = {
        fmt: put_obj(shared_root, maritime_shared_key(fmt),
                     f"SYNTHETIC-MARITIME-{fmt}")
        for fmt in PUBLIC_FORMATS
    }
    maritime_meta = {
        "version": LOCKED_MARITIME,
        "materialVersion": LOCKED_MARITIME,
        "sourceSha256": LOCKED_MARITIME_SOURCE,
        "geometryType": "LineString",
        "label": "synthetic-maritime",
        "shared": True,
        "historicalUse": False,
        "temporal": "shared-modern-reference",
        "license": "synthetic-fixture-test-only",
        "formats": maritime_formats,
    }
    synthetic_prov = {
        "kind": "synthetic-fixture-only",
        "year": year,
        "sourceVersion": None,
        "baseVersion": None,
        "sourceLabel": None,
        "effectiveSourceSha256": None,
        "effectiveSourceBytes": None,
        "license": "synthetic-fixture-test-only",
        "publicEligible": False,
        "verified": False,
        "authorization": {"authorized": False, "publicEligible": False,
                          "reason": "synthetic-fixture-only"},
    }
    derived_doc = {
        "schemaVersion": 1,
        "kind": "ctamap-layer-public-manifest",
        "packageVersion": "layer-native-v1",
        "year": year,
        "license": "synthetic-fixture-test-only",
        "syntheticFixture": True,
        "previewOnly": True,
        "use": "synthetic fixture only; not a real year package",
        "sourceProvenance": synthetic_prov,
        "layers": admin_layers,
    }
    public_whole_layers = dict(admin_layers)
    public_whole_layers["maritime"] = maritime_meta
    whole_doc = {
        "schemaVersion": 1,
        "kind": "ctamap-layer-public-manifest",
        "packageVersion": "layer-native-v1",
        "year": year,
        "license": "synthetic-fixture-test-only",
        "syntheticFixture": True,
        "previewOnly": True,
        "use": "synthetic fixture only; not a real year package",
        "sourceProvenance": synthetic_prov,
        "layers": public_whole_layers,
        "whole": {
            "version": "layer-native-v1",
            "year": year,
            "formats": whole_formats,
        },
    }
    _write_json(derived_root / "public-manifest.json", derived_doc)
    _write_json(whole_root / "public-manifest.json", whole_doc)
    return {
        "root": str(root),
        "exportRoot": str(export),
        "derivedRoot": str(derived_root),
        "wholeRoot": str(whole_root),
        "sharedRoot": str(shared_root),
        "year": year,
    }


def synthetic_smoke(root: Path, year: int = 2026) -> dict:
    root = Path(root)
    fixture = create_synthetic_export(root, year)
    output = root / "native-annual"
    receipt_path = root / "receipts" / "synthetic_fixture.json"
    receipt = stitch_exporter(
        year, None, fixture["derivedRoot"], fixture["wholeRoot"], fixture["sharedRoot"],
        fixture["exportRoot"], output, synthetic=True, receipt_path=receipt_path)
    return {
        "schema": "ctamap.native-annual-year-generator.synthetic-smoke.v1",
        "syntheticOnly": True,
        "year": year,
        "fixture": fixture,
        "outputRoot": str(output),
        "receiptPath": str(receipt_path),
        "receipt": receipt,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", nargs="?", default="plan",
                        choices=["plan", "stitch", "synthetic-smoke"],
                        help="plan(默认只读元数据) / stitch(显式真实导出物拼接) / synthetic-smoke(小夹具)")
    parser.add_argument("--year", type=int, default=2026)
    parser.add_argument("--source-manifest")
    parser.add_argument("--selection-mode", action="store_true",
                        help="显式声明 source-manifest 为新选源 effective-clean-source manifest，必须同时提供两个 raw pin")
    parser.add_argument("--source-manifest-sha256",
                        help="外部可信调用方持有的 source-manifest 文件 raw SHA-256")
    parser.add_argument("--selection-manifest-sha256",
                        help="外部可信调用方持有的 selection manifest raw SHA-256（核对顶层及逐年绑定）")
    parser.add_argument("--exporter-root")
    parser.add_argument("--derived-root")
    parser.add_argument("--whole-root")
    parser.add_argument("--shared-root")
    parser.add_argument("--shared-manifest")
    parser.add_argument("--shared-manifest-sha256")
    parser.add_argument("--output")
    parser.add_argument("--receipt")
    parser.add_argument("--link-mode", choices=["copy", "hardlink"], default="copy",
                        help="stage5 materializer storage mode; default copy keeps 1999 behavior")
    parser.add_argument("--root", help="synthetic-smoke 输出根目录")
    args = parser.parse_args(argv)
    try:
        selection_flags_used = (
            args.selection_mode or args.source_manifest_sha256 is not None or
            args.selection_manifest_sha256 is not None)
        if selection_flags_used:
            if not args.selection_mode:
                raise Refusal("--source-manifest-sha256/--selection-manifest-sha256 需要显式 --selection-mode")
            if not args.source_manifest_sha256 or not args.selection_manifest_sha256:
                raise Refusal("--selection-mode 必须同时提供 --source-manifest-sha256 与 --selection-manifest-sha256")
        if args.mode == "plan":
            result = plan(args.year, args.source_manifest, args.exporter_root,
                          args.derived_root, args.whole_root, args.shared_root,
                          selection_mode=args.selection_mode,
                          expected_source_manifest_sha256=args.source_manifest_sha256,
                          expected_selection_manifest_sha256=args.selection_manifest_sha256)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        if args.mode == "synthetic-smoke":
            if not args.root:
                raise Refusal("synthetic-smoke 需要 --root 全新目录")
            result = synthetic_smoke(Path(args.root), args.year)
            print(json.dumps({"allOk": True, "syntheticOnly": True,
                              "outputRoot": result["outputRoot"],
                              "receiptPath": result["receiptPath"]}, ensure_ascii=False))
            return 0
        if args.mode == "stitch":
            if not args.output:
                raise Refusal("stitch 需要 --output 全新目录")
            if not args.source_manifest:
                raise Refusal("stitch 需要 --source-manifest 绑定 clean R1/R2/NLD")
            source_record = load_source_manifest(
                Path(args.source_manifest), args.year,
                selection_mode=args.selection_mode,
                expected_source_manifest_sha256=args.source_manifest_sha256,
                expected_selection_manifest_sha256=args.selection_manifest_sha256)
            if bool(args.shared_manifest) != bool(args.shared_manifest_sha256):
                raise Refusal("--shared-manifest and --shared-manifest-sha256 must be supplied together")
            shared_record = (load_shared_manifest_record(Path(args.shared_manifest), args.shared_manifest_sha256)
                             if args.shared_manifest else None)
            receipt = stitch_exporter(
                args.year, source_record, args.derived_root, args.whole_root,
                args.shared_root, args.exporter_root, Path(args.output), synthetic=False,
                receipt_path=Path(args.receipt) if args.receipt else None,
                shared_manifest_record=shared_record, link_mode=args.link_mode)
            print(json.dumps({"year": args.year, "publicEligible": receipt["publicEligible"],
                              "license": receipt["license"],
                              "outputRoot": receipt["result"]["outputRoot"],
                              "objectCount": receipt["result"]["objectCount"],
                              "indexSha256": receipt["result"]["indexSha256"]},
                             ensure_ascii=False))
            return 0
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        return 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
