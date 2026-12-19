#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Composed annual-page generator: detail pages + contract-aware generic nav fix.

Drop-in generator-script for the existing assembler hook
``--years-generator-script`` (hook passes --input/--output/--commit). Runtime
paths and trust pins are supplied explicitly via --config, environment
variables, or CLI flags; this file contains no machine-specific paths:

  CTAMAP_GEN_CONFIG              optional JSON with keys below
  CTAMAP_GEN_REPO                git repo path (read-only)
  CTAMAP_GEN_PUBLIC_ROOT         real public data root (read-only)
  CTAMAP_GEN_CONTRACT            availability contract JSON path
  CTAMAP_GEN_CONTRACT_SHA256     expected contract file sha256 (required)
  CTAMAP_GEN_MODULE_SHA256       expected generic_year_nav.py sha256 (required)
  CTAMAP_GEN_DETAIL_PINS_JSON    optional year->{bytes,sha256} detail pin map;
                                 required when contract differs from the
                                 builder profile's pinned contract

It copies the 78 old year pages from --input into --output, renders the exact
detail pages for the builder profile at --commit, and corrects only the
existing 1509-byte generic template navigation using the mainline builder's
``_availability_for_year`` through the pinned generic_year_nav side module.
No new page template; no builder reimplementation; no silent pin skips.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

PINNED_CONTRACT_SHA256 = "b680cfd09560a05bf7d0d0a930482eb2885db652ec7bc5fbdd5d0b0e78d3e977"

# Commit/builder profiles this candidate can compose with. Detail pins are only
# reused when the contract sha matches the profile's pinned contract; any other
# contract requires an explicit detail pin JSON (fail-closed, never skipped).
PROFILES = {
    "382ca0566b059714cdd7fb92222543efe2dc0408ee430ed8b0ef301bc58f9371": {
        "name": "e74-2006-fix",
        "pinned_contract_sha256": PINNED_CONTRACT_SHA256,
        "detail_years": (1949, 2006),
        "pins_1999_only": {
            1949: {"bytes": 34830, "sha256": "eb9cec9c5d6da2871d4139567cfc9bc8b32da3b21064d6de6d5e7848fa93298b"},
            2006: {"bytes": 30875, "sha256": "3184ae830ebda06bfb3aef28b7abdfa1a1b41bf13c63a29ddbdaeef16a8204b2"},
        },
    },
    "60f6ec0117923a8baf43208587d56749768a44e7e3e6e8d1afa6474932b4ea14": {
        "name": "generic-plus-2010-content",
        "pinned_contract_sha256": PINNED_CONTRACT_SHA256,
        "detail_years": (1949, 2006, 2010),
        "pins_1999_only": {
            1949: {"bytes": 34830, "sha256": "eb9cec9c5d6da2871d4139567cfc9bc8b32da3b21064d6de6d5e7848fa93298b"},
            2006: {"bytes": 30875, "sha256": "3184ae830ebda06bfb3aef28b7abdfa1a1b41bf13c63a29ddbdaeef16a8204b2"},
            2010: {"bytes": 30594, "sha256": "a268b15ee5bd9f4974878d27c3d0afc1fd1fbd33e031a28e9034287a981038eb"},
        },
    },
}

CONFIG_KEYS = (
    "repo",
    "public_root",
    "contract",
    "contract_sha256",
    "module_sha256",
    "detail_pins_json",
    "builder_sha256",
    "detail_years",
)
ENV_MAP = {
    "repo": "CTAMAP_GEN_REPO",
    "public_root": "CTAMAP_GEN_PUBLIC_ROOT",
    "contract": "CTAMAP_GEN_CONTRACT",
    "contract_sha256": "CTAMAP_GEN_CONTRACT_SHA256",
    "module_sha256": "CTAMAP_GEN_MODULE_SHA256",
    "detail_pins_json": "CTAMAP_GEN_DETAIL_PINS_JSON",
    "builder_sha256": "CTAMAP_GEN_BUILDER_SHA256",
    "detail_years": "CTAMAP_GEN_DETAIL_YEARS",
}


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def fail(message: str) -> "NoReturn":
    print(f"ERROR: {message}", file=sys.stderr)
    raise SystemExit(2)


def resolve_config(args) -> dict:
    cfg_path = args.config or os.environ.get("CTAMAP_GEN_CONFIG")
    cfg: dict = {}
    if cfg_path:
        p = Path(cfg_path).expanduser()
        if not p.is_file():
            fail(f"config JSON missing: {p}")
        try:
            cfg = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            fail(f"config JSON invalid: {exc}")
        if not isinstance(cfg, dict):
            fail("config JSON must be an object")
    out = {}
    for key in CONFIG_KEYS:
        value = getattr(args, key, None)
        if value in (None, ""):
            value = os.environ.get(ENV_MAP[key])
        if value in (None, ""):
            value = cfg.get(key)
        out[key] = value
    required = ("repo", "public_root", "contract", "contract_sha256", "module_sha256")
    missing = [k for k in required if not out.get(k)]
    if missing:
        fail(
            "missing explicit generator config: "
            + ", ".join(f"{k} (--{k.replace('_', '-')}/{ENV_MAP[k]}/config)" for k in missing)
        )
    return out


def load_nav_module(expected_sha256: str):
    module_path = Path(__file__).resolve().with_name("generic_year_nav.py")
    if not module_path.is_file():
        fail(f"side module missing: {module_path}")
    actual = sha256_bytes(module_path.read_bytes())
    if actual != expected_sha256:
        fail(f"side module SHA mismatch: {actual} != {expected_sha256}")
    spec = importlib.util.spec_from_file_location("ctamap_generic_year_nav", module_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod, actual, module_path


def parse_detail_years(value):
    if value in (None, ""):
        return None
    if isinstance(value, str):
        parts = [p.strip() for p in value.split(",") if p.strip()]
    elif isinstance(value, (list, tuple)):
        parts = list(value)
    else:
        fail("detail_years must be a comma-separated string or array of years")
    years = []
    for part in parts:
        try:
            year = int(part)
        except (TypeError, ValueError):
            fail(f"detail_years contains non-year value: {part!r}")
        if not (1949 <= year <= 2026):
            fail(f"detail_years out of range: {year}")
        if year in years:
            fail(f"detail_years duplicate year: {year}")
        years.append(year)
    if not years:
        fail("detail_years must not be empty")
    return tuple(sorted(years))


def resolve_profile(actual_builder_sha: str, declared_pin: str | None, declared_years):
    declared_pin = (declared_pin or "").strip().lower() or None
    profile = PROFILES.get(actual_builder_sha)
    if declared_pin:
        if declared_pin != actual_builder_sha:
            fail(f"declared builder SHA mismatch: {actual_builder_sha} != {declared_pin}")
        if not declared_years:
            fail("explicit builder_sha256 requires detail_years declaration")
        return {
            "name": "explicit-declared",
            "pinned_contract_sha256": None,
            "detail_years": tuple(declared_years),
            "pins_1999_only": {},
        }
    if profile is None:
        fail(
            f"builder SHA not in supported profiles: {actual_builder_sha}; "
            "supply explicit builder_sha256 + detail_years + detail_pins_json"
        )
    if declared_years:
        fail("detail_years override requires explicit matching builder_sha256 and detail_pins_json")
    return profile


def load_builder(commit: str, repo: Path, temp_dir: Path):
    blob = subprocess.run(
        ["git", "-C", str(repo), "show", f"{commit}:web-next/tools/build_year_pages.py"],
        capture_output=True,
    )
    if blob.returncode != 0:
        fail(f"cannot read builder at {commit}: {blob.stderr.decode('utf-8', 'replace')[:200]}")
    sha = sha256_bytes(blob.stdout)
    builder = temp_dir / "build_year_pages.py"
    builder.write_bytes(blob.stdout)
    spec = importlib.util.spec_from_file_location("ctamap_annual_builder", builder)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod, sha


def resolve_detail_pins(profile: dict, contract_sha: str, explicit_path: str | None) -> tuple[dict, str]:
    if contract_sha == profile.get("pinned_contract_sha256"):
        return profile["pins_1999_only"], "profile_pinned_contract"
    if not explicit_path:
        fail(
            f"contract SHA {contract_sha} differs from profile pinned contract "
            f"{profile.get('pinned_contract_sha256')}; explicit detail pins JSON "
            "(CTAMAP_GEN_DETAIL_PINS_JSON / --detail-pins-json) required; refusing to skip detail pin checks"
        )
    p = Path(explicit_path).expanduser()
    if not p.is_file():
        fail(f"detail pins JSON missing: {p}")
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        fail(f"detail pins JSON invalid: {exc}")
    if not isinstance(raw, dict):
        fail("detail pins JSON must be an object mapping year -> {bytes,sha256}")
    pins = {}
    for key, value in raw.items():
        try:
            year = int(key)
        except (TypeError, ValueError):
            fail(f"detail pins JSON has non-year key: {key!r}")
        if not isinstance(value, dict) or not isinstance(value.get("bytes"), int) or not isinstance(value.get("sha256"), str):
            fail(f"detail pins JSON entry for {year} must be {{bytes:int, sha256:str}}")
        pins[year] = {"bytes": value["bytes"], "sha256": value["sha256"]}
    return pins, p.as_posix()


def resolve_input_pages(input_dir: Path) -> Path:
    nested = input_dir / "years"
    if (nested / "1949" / "index.html").is_file():
        return nested
    return input_dir


def copy_old_years(input_pages: Path, output_dir: Path) -> None:
    if not input_pages.is_dir():
        fail(f"input years dir missing: {input_pages}")
    if output_dir.exists():
        fail(f"output staging dir already exists: {output_dir}")
    shutil.copytree(input_pages, output_dir, symlinks=False)
    for year in range(1949, 2027):
        page = output_dir / str(year) / "index.html"
        if not page.is_file():
            fail(f"input years dir missing page for {year}: {page}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", required=True, help="old package root or its years/ dir (78 pages, read-only)")
    parser.add_argument("--output", required=True, help="new staging dir to create")
    parser.add_argument("--commit", required=True, help="git commit with a supported builder profile")
    parser.add_argument("--repo")
    parser.add_argument("--public-root")
    parser.add_argument("--contract")
    parser.add_argument("--contract-sha256")
    parser.add_argument("--module-sha256")
    parser.add_argument("--detail-pins-json")
    parser.add_argument("--builder-sha256")
    parser.add_argument("--detail-years")
    parser.add_argument("--config", help="JSON config with the explicit generator inputs")
    args = parser.parse_args(argv)

    cfg = resolve_config(args)
    input_dir = Path(args.input).resolve()
    output_dir = Path(args.output).resolve()
    repo = Path(cfg["repo"]).expanduser().resolve()
    public_root = Path(cfg["public_root"]).expanduser().resolve()
    contract_path = Path(cfg["contract"]).expanduser().resolve()
    expected_contract_sha = str(cfg["contract_sha256"]).strip().lower()
    expected_module_sha = str(cfg["module_sha256"]).strip().lower()
    detail_pins_json = cfg.get("detail_pins_json")
    declared_builder_sha = cfg.get("builder_sha256")
    declared_detail_years = parse_detail_years(cfg.get("detail_years"))

    # Fail closed before copying/writing anything.
    gnav, actual_module_sha, module_path = load_nav_module(expected_module_sha)
    if not contract_path.is_file():
        fail(f"contract file missing: {contract_path}")
    actual_contract_sha = sha256_bytes(contract_path.read_bytes())
    if actual_contract_sha != expected_contract_sha:
        fail(f"contract SHA mismatch: {actual_contract_sha} != {expected_contract_sha}")

    input_pages = resolve_input_pages(input_dir)
    if not input_pages.is_dir():
        fail(f"input years dir missing: {input_pages}")
    if output_dir.exists():
        fail(f"output staging dir already exists: {output_dir}")

    with tempfile.TemporaryDirectory(prefix="ctamap-annual-builder-", dir=str(output_dir.parent)) as tmp:
        byp, builder_sha = load_builder(args.commit, repo, Path(tmp))
        profile = resolve_profile(builder_sha, declared_builder_sha, declared_detail_years)
        detail_pins, detail_pins_source = resolve_detail_pins(
            profile, actual_contract_sha, detail_pins_json
        )
        detail_years = tuple(profile["detail_years"])
        for year in detail_years:
            if year not in detail_pins:
                fail(f"detail pins missing year {year}; refusing to skip detail pin checks")
        contract = byp.load_availability_contract(contract_path)
        all_data = byp.collect_public_data(public_root)
        by_year = {int(item["year"]): item for item in all_data}
        if sorted(by_year) != list(range(1949, 2027)) or len(all_data) != 78:
            fail(f"public-root year set mismatch: {sorted(by_year)[:5]}... count={len(all_data)}")
        copy_old_years(input_pages, output_dir)
        detail_written = {}
        for year in detail_years:
            page = byp.render_public_year_html(by_year[year], all_data, contract)
            data = page.replace("\n", "\r\n").encode("utf-8")
            target = output_dir / str(year) / "index.html"
            target.write_bytes(data)
            actual = {"bytes": len(data), "sha256": sha256_bytes(data)}
            expected = detail_pins[year]
            if actual != expected:
                fail(f"year {year} detail page pin mismatch: {actual} != {expected}")
            detail_written[str(year)] = actual
        nav_summary = gnav.transform_directory(
            output_dir,
            contract,
            byp._availability_for_year,
            protected_years=detail_years,
        )

    summary = {
        "schema": "ctamap.annual_pages_with_generic_nav.v1",
        "commit": args.commit,
        "builder_sha256": builder_sha,
        "builder_profile": profile["name"],
        "contract_sha256": actual_contract_sha,
        "module_sha256": actual_module_sha,
        "module_path": module_path.name,
        "detail_pins_source": detail_pins_source,
        "input_years": input_pages.as_posix(),
        "output_years": output_dir.as_posix(),
        "detail_years": list(detail_years),
        "detail_pages": detail_written,
        "generic_nav": nav_summary,
        "preserved_1999_expected_sha256": "bff39ac7c54abbfe5b771b206dc9b4cad5e5f16272f2680ebb2d255575bb3986",
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
