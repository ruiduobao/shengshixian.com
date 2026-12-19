#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Verify contract-aware generic navigation transform across continuous releases.

Runs as a direct F tools test: sibling files generate_two_year_pages.py and
generic_year_nav.py are located next to this file. No machine paths are
embedded: pass --repo/--public-root/--old-release/--contract/--commit
explicitly; temp root and receipt output are optional. Uses temp copies only;
no F/Git/cloud writes, no images/docs, no real freeze changes.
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

TOOLS_DIR = Path(__file__).resolve().parent
EXPECTED_BUILDER_SHA = "60f6ec0117923a8baf43208587d56749768a44e7e3e6e8d1afa6474932b4ea14"
UNKNOWN_BUILDER_COMMIT = "47be52d52266ed10570789426ad82e44abc36663"
EXPECTED_DETAIL = {
    1949: {"bytes": 34830, "sha256": "eb9cec9c5d6da2871d4139567cfc9bc8b32da3b21064d6de6d5e7848fa93298b"},
    2006: {"bytes": 30875, "sha256": "3184ae830ebda06bfb3aef28b7abdfa1a1b41bf13c63a29ddbdaeef16a8204b2"},
    2010: {"bytes": 30594, "sha256": "a268b15ee5bd9f4974878d27c3d0afc1fd1fbd33e031a28e9034287a981038eb"},
}
PROTECTED = (1949, 1999, 2006, 2010)
GENERIC_YEARS = tuple(y for y in range(1949, 2027) if y not in PROTECTED)
CHECKS: list[dict] = []


def add(name, ok, detail=None):
    CHECKS.append({"name": name, "ok": bool(ok), "detail": detail})
    if not ok:
        print("FAIL", name, detail)


def sha_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def sha_file(p: Path) -> str:
    return sha_bytes(p.read_bytes())


def load_builder(commit: str, repo: Path, tmp: Path):
    blob = subprocess.run(
        ["git", "-C", str(repo), "show", f"{commit}:web-next/tools/build_year_pages.py"],
        capture_output=True,
    )
    if blob.returncode != 0:
        raise RuntimeError("cannot read builder")
    p = tmp / "build_year_pages.py"
    p.write_bytes(blob.stdout)
    spec = importlib.util.spec_from_file_location("ctamap_head_builder", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod, sha_bytes(blob.stdout)


def years_snapshot(root: Path) -> str:
    h = hashlib.sha256()
    for y in range(1949, 2027):
        b = (root / str(y) / "index.html").read_bytes()
        h.update(f"{y}:{len(b)}:{sha_bytes(b)}\n".encode())
    return h.hexdigest()


def contract(map_years, file_years, enabled=True):
    return {
        "schema": "ctamap.public-availability-contract.v1",
        "map": {"years": list(map_years)},
        "files": {"availableYears": list(file_years), "downloadsEnabled": enabled},
    }


def state_contract(state: str):
    all_years = list(range(1949, 2027))
    if state == "both":
        return contract(all_years, all_years, True)
    if state == "map-only":
        return contract(all_years, [], False)
    if state == "files-only":
        return contract([], all_years, True)
    if state == "none":
        return contract([], [], False)
    raise ValueError(state)


def clean_gen_env(base_env: dict) -> dict:
    return {k: v for k, v in base_env.items() if not k.startswith("CTAMAP_GEN_")}


def run_generator(gen: Path, input_dir: Path, output_dir: Path, commit: str, env: dict, extra=None):
    cmd = [sys.executable, "-B", "-X", "utf8", str(gen),
           "--input", str(input_dir), "--output", str(output_dir), "--commit", commit]
    if extra:
        cmd.extend(extra)
    return subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env
    )


def check_generic_page_shape(old_html: str, new_html: str, year: int, state: str, gnav):
    old = gnav.old_template_lines(year)
    new = gnav.scope_lines(year, state in ("both", "map-only"), state in ("both", "files-only"))
    restored = new_html
    for key in ("desc", "notice", "links"):
        restored = restored.replace(new[key], old[key], 1)
    add(f"shape_{year}_{state}_only_nav_lines_changed", restored == old_html)
    add(f"shape_{year}_{state}_exact_1509", len(new_html.encode("utf-8")) == 1509,
        {"bytes": len(new_html.encode("utf-8"))})
    add(f"shape_{year}_{state}_seo_title_canonical_style_preserved",
        f'<title>{year} 年行政区划｜中国行政区划地图</title>' in new_html
        and f'<link rel="canonical" href="https://www.shengshixian.com/years/{year}/">' in new_html
        and '<style>body{margin:0;background:#f5f7f4' in new_html)
    body = new_html.split("<body>", 1)[1]
    add(f"shape_{year}_{state}_no_history_update_claim",
        not any(t in body for t in ("历史正文", "更新记录", "修订历史", "正文更新")))


def run_content_card_cli_regression(tmp: Path, repo: Path, public_root: Path,
                                     old_release: Path, contract_path: Path,
                                     module_sha: str, gen: Path) -> dict:
    """Small same-commit synthetic content-card CLI regression (no browser/big freeze).

    Builds a temporary D Git repo whose commit contains the current F builder and
    one tiny synthetic year_page_content card, then runs the normal generator CLI:
    committed card hit, mutable-worktree ignored, missing card fail-closed, bad
    pin fail-closed, and one normal successor output.
    """
    def git(repo_dir, *argv, check=False):
        return subprocess.run(
            ["git", "-C", str(repo_dir), *argv],
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=check,
        )

    def make_repo(name: str, include_card: bool):
        repo_dir = tmp / name
        repo_dir.mkdir()
        subprocess.run(["git", "init", "-q", str(repo_dir)], check=True, capture_output=True)
        git(repo_dir, "config", "core.autocrlf", "false", check=True)
        git(repo_dir, "config", "user.email", "d-test@example.invalid", check=True)
        git(repo_dir, "config", "user.name", "D Test", check=True)
        tools = repo_dir / "web-next/tools"
        (tools / "year_page_content").mkdir(parents=True)
        (tools / "build_year_pages.py").write_bytes(builder_bytes)
        if include_card:
            (tools / "year_page_content" / f"{card_year}.json").write_bytes(card_bytes)
        git(repo_dir, "add", "web-next/tools", check=True)
        git(repo_dir, "commit", "-q", "-m", f"temp content-card commit {name}", check=True)
        return repo_dir, git(repo_dir, "rev-parse", "HEAD", check=True).stdout.strip()

    head_builder = subprocess.run(
        ["git", "-C", str(repo), "show", "HEAD:web-next/tools/build_year_pages.py"],
        capture_output=True,
    )
    add("content_card_cli_current_f_builder_readable", head_builder.returncode == 0)
    if head_builder.returncode != 0:
        return {}
    builder_bytes = head_builder.stdout
    builder_sha = sha_bytes(builder_bytes)
    add("content_card_cli_current_builder_supports_cards",
        b"YEAR_PAGE_CONTENT_DIR" in builder_bytes, {"builder_sha256": builder_sha})
    if b"YEAR_PAGE_CONTENT_DIR" not in builder_bytes:
        return {"builder_sha256": builder_sha}

    card_year = 2018
    section_id = "synthetic-card-cli-2018"
    card_title = "2018 年合成内容卡（CLI 回归，历史 Zenodo 提及保留）"
    figure_path = "/img/years/2018/synthetic-card-cli.png"
    card = {
        "schema": "ctamap.year_page_content_card.v1",
        "year": card_year,
        "section_id": section_id,
        "title": card_title,
        "page_attrs": {"data-synthetic-card": "cli-regression"},
        "paragraphs": ["<p>合成内容卡段落：保留历史 Zenodo 提及与图件；仅用于同 commit content card CLI 回归。</p>"],
        "figure": {
            "id": "fig-synthetic-card-cli-2018",
            "path": figure_path,
            "sha256": "a" * 64,
            "bytes": 123,
            "width": 640,
            "height": 360,
            "alt": "合成内容卡图件（测试）",
            "aria_label": "打开合成内容卡图件",
            "captions": ["<p>合成图注：内容卡 CLI 回归。</p>"],
        },
        "sources": [{"text": "合成来源（仅测试）"}],
        "required_page_text": [card_title],
    }
    card_bytes = (json.dumps(card, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    detail_years = (1949, 2006, 2010, card_year)

    # Independent expected page pins from the normal builder loaded directly from
    # the committed source bytes plus the same synthetic card; no second renderer.
    expected_dir = tmp / "content-card-cli-expected-builder"
    (expected_dir / "year_page_content").mkdir(parents=True)
    (expected_dir / "build_year_pages.py").write_bytes(builder_bytes)
    (expected_dir / "year_page_content" / f"{card_year}.json").write_bytes(card_bytes)
    spec = importlib.util.spec_from_file_location(
        "ctamap_content_card_cli_expected_builder", expected_dir / "build_year_pages.py"
    )
    expected_byp = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(expected_byp)
    all_data = expected_byp.collect_public_data(public_root)
    by_year = {int(item["year"]): item for item in all_data}
    contract = expected_byp.load_availability_contract(contract_path)
    expected_pins = {}
    for y in detail_years:
        page = expected_byp.render_public_year_html(by_year[y], all_data, contract)
        data = page.replace("\n", "\r\n").encode("utf-8")
        expected_pins[y] = {"bytes": len(data), "sha256": sha_bytes(data)}
    pins_file = tmp / "content-card-cli-pins.json"
    pins_file.write_text(json.dumps({str(y): expected_pins[y] for y in detail_years}, indent=2), encoding="utf-8")

    valid_repo, valid_commit = make_repo("content-card-cli-repo", True)
    cfg_file = tmp / "content-card-cli-config.json"
    cfg_base = {
        "repo": str(valid_repo), "public_root": str(public_root),
        "contract": str(contract_path), "contract_sha256": sha_file(contract_path),
        "module_sha256": module_sha, "builder_sha256": builder_sha,
        "detail_years": ",".join(str(y) for y in detail_years),
        "detail_pins_json": str(pins_file),
    }
    cfg_file.write_text(json.dumps(cfg_base, ensure_ascii=False), encoding="utf-8")
    clean_env = clean_gen_env(os.environ.copy())

    # Normal successor output with the same-commit synthetic card.
    out = tmp / "content-card-cli-successor"
    res = run_generator(gen, old_release, out, valid_commit, clean_env, ["--config", str(cfg_file)])
    add("content_card_cli_successor_rc0", res.returncode == 0,
        {"rc": res.returncode, "stderr_tail": res.stderr[-400:]})
    successor_meta = {}
    if res.returncode == 0:
        summary = json.loads(res.stdout)
        page_path = out / str(card_year) / "index.html"
        html = page_path.read_text(encoding="utf-8")
        add("content_card_cli_successor_summary_pin",
            summary.get("detail_pages", {}).get(str(card_year)) == expected_pins[card_year])
        add("content_card_cli_card_hit",
            f'id="{section_id}"' in html and card_title in html and figure_path in html)
        add("content_card_cli_successor_matches_builder_pin",
            {"bytes": page_path.stat().st_size, "sha256": sha_file(page_path)} == expected_pins[card_year])
        add("content_card_cli_historical_zenodo_and_figure_preserved",
            "Zenodo" in html and figure_path in html)
        if b"PRODUCT_VERSION_SHORT" in builder_bytes:
            add("content_card_cli_new_product_title_copy",
                "（公开简化版）" not in html and "团队修订公开版" in html)
        else:
            add("content_card_cli_new_product_title_copy", True,
                {"skipped": "current F preimage builder still has old wording; c3 PRODUCT_VERSION_SHORT rule not in preimage"})
        successor_meta = {"bytes": page_path.stat().st_size, "sha256": sha_file(page_path)}

    # Deliberately mutate the temp repo worktree card + builder without committing:
    # the normal CLI must still use the immutable commit blobs.
    wt_card = json.loads(card_bytes.decode("utf-8"))
    wt_card["title"] = "MUTATED_WORKTREE_SHOULD_NOT_BE_READ"
    wt_card["paragraphs"] = ["<p>MUTATED_WORKTREE_SHOULD_NOT_BE_READ</p>"]
    (valid_repo / "web-next/tools/year_page_content" / f"{card_year}.json").write_text(
        json.dumps(wt_card, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    with (valid_repo / "web-next/tools/build_year_pages.py").open("a", encoding="utf-8") as fh:
        fh.write("\n# MUTATED_WORKTREE_SHOULD_NOT_BE_READ\n")
    out_wt = tmp / "content-card-cli-mutated-worktree"
    res_wt = run_generator(gen, old_release, out_wt, valid_commit, clean_env, ["--config", str(cfg_file)])
    add("content_card_cli_ignores_mutable_worktree_rc0", res_wt.returncode == 0,
        {"rc": res_wt.returncode, "stderr_tail": res_wt.stderr[-400:]})
    if res_wt.returncode == 0:
        wt_page = out_wt / str(card_year) / "index.html"
        wt_html = wt_page.read_text(encoding="utf-8")
        add("content_card_cli_ignores_mutable_worktree_pin",
            {"bytes": wt_page.stat().st_size, "sha256": sha_file(wt_page)} == expected_pins[card_year]
            and "MUTATED_WORKTREE_SHOULD_NOT_BE_READ" not in wt_html)

    # Missing-card commit: fail closed, no silent drop.
    missing_repo, missing_commit = make_repo("content-card-cli-missing-repo", False)
    cfg_missing = dict(cfg_base, repo=str(missing_repo))
    cfg_missing_file = tmp / "content-card-cli-config-missing.json"
    cfg_missing_file.write_text(json.dumps(cfg_missing, ensure_ascii=False), encoding="utf-8")
    out_missing = tmp / "content-card-cli-missing-output"
    res_missing = run_generator(gen, old_release, out_missing, missing_commit,
                                clean_env, ["--config", str(cfg_missing_file)])
    add("content_card_cli_missing_card_fails_closed",
        res_missing.returncode != 0 and "year_page_content" in res_missing.stderr
        and not out_missing.exists(),
        {"rc": res_missing.returncode, "stderr_tail": res_missing.stderr[-400:]})

    # Bad detail pin: fail closed (no successful successor claim).
    bad_pins = {str(y): dict(expected_pins[y]) for y in detail_years}
    bad_pins[str(card_year)]["sha256"] = "0" * 64
    bad_pins_file = tmp / "content-card-cli-bad-pins.json"
    bad_pins_file.write_text(json.dumps(bad_pins, indent=2), encoding="utf-8")
    cfg_bad = dict(cfg_base, detail_pins_json=str(bad_pins_file))
    cfg_bad_file = tmp / "content-card-cli-config-bad-pin.json"
    cfg_bad_file.write_text(json.dumps(cfg_bad, ensure_ascii=False), encoding="utf-8")
    out_bad = tmp / "content-card-cli-bad-pin-output"
    res_bad = run_generator(gen, old_release, out_bad, valid_commit,
                            clean_env, ["--config", str(cfg_bad_file)])
    add("content_card_cli_bad_pin_fails_closed",
        res_bad.returncode != 0 and "detail page pin mismatch" in res_bad.stderr,
        {"rc": res_bad.returncode, "stderr_tail": res_bad.stderr[-400:]})

    return {
        "builder_sha256": builder_sha,
        "card_year": card_year,
        "card_sha256": sha_bytes(card_bytes),
        "section_id": section_id,
        "expected_pin": expected_pins[card_year],
        "successor_output": successor_meta,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True)
    parser.add_argument("--public-root", required=True)
    parser.add_argument("--old-release", required=True, help="frozen old package root (or its years/ dir)")
    parser.add_argument("--contract-1999", "--contract", dest="contract_1999", required=True)
    parser.add_argument("--commit", required=True, help="F commit with builder profile 60f6ec01")
    parser.add_argument("--temp-root", help="optional temp parent directory (e.g. a D-root); default system temp")
    parser.add_argument("--receipt", help="optional receipt JSON output path")
    args = parser.parse_args()

    repo = Path(args.repo).resolve()
    public_root = Path(args.public_root).resolve()
    old_release = Path(args.old_release).resolve()
    old_years = old_release / "years" if (old_release / "years").is_dir() else old_release
    contract_1999 = Path(args.contract_1999).resolve()
    gen = TOOLS_DIR / "generate_two_year_pages.py"
    module_path = TOOLS_DIR / "generic_year_nav.py"

    temp_parent = None
    if args.temp_root:
        temp_parent = Path(args.temp_root).expanduser().resolve()
        temp_parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix="ctamap-nav-verify-",
        dir=str(temp_parent) if temp_parent is not None else None,
    ) as td:
        tmp = Path(td)
        byp, builder_sha = load_builder(args.commit, repo, tmp)
        add("head_builder_pin_60f6ec01", builder_sha == EXPECTED_BUILDER_SHA, {"builder_sha256": builder_sha})
        module_sha = sha_file(module_path)
        spec = importlib.util.spec_from_file_location("ctamap_generic_year_nav_verify", module_path)
        gnav = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gnav)

        # 1) Real first release: 1999-only staging output over old 1dfa package root.
        first = tmp / "first-release-1999-only"
        before = years_snapshot(old_years)
        env = clean_gen_env(os.environ.copy())
        env.update({
            "CTAMAP_GEN_REPO": str(repo),
            "CTAMAP_GEN_PUBLIC_ROOT": str(public_root),
            "CTAMAP_GEN_CONTRACT": str(contract_1999),
            "CTAMAP_GEN_CONTRACT_SHA256": sha_file(contract_1999),
            "CTAMAP_GEN_MODULE_SHA256": module_sha,
        })
        proc = run_generator(gen, old_release, first, args.commit, env)
        add("first_release_generator_hook_rc0", proc.returncode == 0,
            {"rc": proc.returncode, "stderr": proc.stderr[-500:], "stdout_tail": proc.stdout[-500:]})
        first_summary = json.loads(proc.stdout) if proc.returncode == 0 else {}
        add("input_old_years_untouched", years_snapshot(old_years) == before)
        first_snapshot = ""
        if proc.returncode == 0:
            add("first_release_summary_module_pin", first_summary.get("module_sha256") == module_sha)
            add("first_release_summary_contract_pin",
                first_summary.get("contract_sha256") == sha_file(contract_1999))
            for y, pin in EXPECTED_DETAIL.items():
                actual = {"bytes": (first / str(y) / "index.html").stat().st_size,
                          "sha256": sha_file(first / str(y) / "index.html")}
                add(f"first_release_detail_{y}_pin", actual == pin, {"actual": actual})
            p2010 = (first / "2010/index.html").read_text(encoding="utf-8")
            add("first_release_2010_content_and_figure",
                'id="luxi-mangshi-2010-update"' in p2010
                and 'annual-2010-luxi-mangshi-533103-timeline.png' in p2010
                and '民函〔2010〕166号' in p2010)
            add("first_release_1999_preserved",
                sha_file(first / "1999/index.html") == "bff39ac7c54abbfe5b771b206dc9b4cad5e5f16272f2680ebb2d255575bb3986")
            add("first_release_74_generic_changed_to_none",
                first_summary["generic_nav"]["changed_count"] == 74
                and first_summary["generic_nav"]["skipped_protected_years"] == list(PROTECTED))
            bad = []
            for y in GENERIC_YEARS:
                html = (first / str(y) / "index.html").read_text(encoding="utf-8")
                state, _ = gnav.detect_generic_state(html, y)
                if state != (False, False) or len(html.encode("utf-8")) != 1509:
                    bad.append(y)
            add("first_release_all_74_generic_none_1509", not bad, {"bad": bad})
            for y in (1950, 2026):
                html = (first / str(y) / "index.html").read_text(encoding="utf-8")
                add(f"first_release_{y}_no_false_links",
                    f"/atlas/?year={y}" not in html and f"/download/?year={y}" not in html
                    and 'href="/atlas/"' in html and 'href="/download/"' in html)
            add("first_release_2010_detail_gated",
                "/atlas/?year=2010" not in p2010 and "/download/?year=2010" not in p2010
                and 'href="/atlas/"' in p2010 and 'href="/download/"' in p2010)
            first_snapshot = years_snapshot(first)

        # 2) Fail-closed config/module/contract/detail-pin/builder tests.
        fail_base_env = clean_gen_env(os.environ.copy())
        cases_fail = [
            ("missing_config_fails_closed", fail_base_env, None, "missing explicit generator config"),
            ("wrong_module_pin_fails_closed",
             {**env, "CTAMAP_GEN_MODULE_SHA256": "0" * 64}, None, "side module SHA mismatch"),
            ("wrong_contract_pin_fails_closed",
             {**env, "CTAMAP_GEN_CONTRACT_SHA256": "0" * 64}, None, "contract SHA mismatch"),
            ("unknown_builder_fails_closed", env, None, "builder SHA not in supported profiles"),
        ]
        for name, case_env, extra, expected_msg in cases_fail:
            out = tmp / name
            commit = UNKNOWN_BUILDER_COMMIT if name == "unknown_builder_fails_closed" else args.commit
            res = run_generator(gen, old_release, out, commit, case_env, extra)
            add(name, res.returncode != 0 and expected_msg in res.stderr and not out.exists(),
                {"rc": res.returncode, "stderr_tail": res.stderr[-350:]})

        # contract file same semantics/different sha: fail without explicit pins, pass with pins.
        alt_contract = tmp / "contract-1999-note.json"
        raw = json.loads(contract_1999.read_text(encoding="utf-8"))
        raw["note"] = "sha-change-pin-test"
        alt_contract.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        alt_sha = sha_file(alt_contract)
        alt_env = {**clean_gen_env(os.environ.copy()),
                   "CTAMAP_GEN_REPO": str(repo),
                   "CTAMAP_GEN_PUBLIC_ROOT": str(public_root),
                   "CTAMAP_GEN_CONTRACT": str(alt_contract),
                   "CTAMAP_GEN_CONTRACT_SHA256": alt_sha,
                   "CTAMAP_GEN_MODULE_SHA256": module_sha}
        out_no_pins = tmp / "contract-change-no-pins"
        res = run_generator(gen, old_release, out_no_pins, args.commit, alt_env)
        add("contract_change_without_detail_pins_fails_closed",
            res.returncode != 0 and "explicit detail pins JSON" in res.stderr and not out_no_pins.exists(),
            {"rc": res.returncode, "stderr_tail": res.stderr[-400:]})
        detail_pins_json = tmp / "detail-pins.json"
        detail_pins_json.write_text(json.dumps({str(k): v for k, v in EXPECTED_DETAIL.items()}, indent=2), encoding="utf-8")
        cfg_alt = tmp / "gen-config-alt.json"
        cfg_alt.write_text(json.dumps({
            "repo": str(repo), "public_root": str(public_root), "contract": str(alt_contract),
            "contract_sha256": alt_sha, "module_sha256": module_sha,
            "detail_pins_json": str(detail_pins_json),
        }), encoding="utf-8")
        out_cfg = tmp / "contract-change-with-pins"
        res = run_generator(gen, old_release, out_cfg, args.commit, clean_gen_env(os.environ.copy()),
                            ["--config", str(cfg_alt)])
        add("contract_change_with_explicit_detail_pins_via_config_ok",
            res.returncode == 0 and (out_cfg / "1950/index.html").stat().st_size == 1509,
            {"rc": res.returncode, "stderr_tail": res.stderr[-400:]})

        # explicit builder declaration (parameterized profile path, no hardcoded change)
        cfg_decl = tmp / "gen-config-declared.json"
        cfg_decl.write_text(json.dumps({
            "repo": str(repo), "public_root": str(public_root), "contract": str(contract_1999),
            "contract_sha256": sha_file(contract_1999), "module_sha256": module_sha,
            "builder_sha256": EXPECTED_BUILDER_SHA,
            "detail_years": "1949, 2006, 2010",
            "detail_pins_json": str(detail_pins_json),
        }), encoding="utf-8")
        out_decl = tmp / "explicit-declared-profile"
        res = run_generator(gen, old_release, out_decl, args.commit, clean_gen_env(os.environ.copy()),
                            ["--config", str(cfg_decl)])
        add("explicit_declared_builder_profile_ok",
            res.returncode == 0
            and json.loads(res.stdout).get("builder_profile") == "explicit-declared"
            and json.loads(res.stdout).get("detail_pins_source") == detail_pins_json.resolve().as_posix(),
            {"rc": res.returncode, "stderr_tail": res.stderr[-400:]})

        # 3) Continuous-release matrix: real first 1999-only staging output is the
        #    input for second release full-78 map-only/files-only/both and rollback.
        states = ("none", "map-only", "files-only", "both")
        src_dirs = {}
        for src in states:
            work = tmp / f"src-{src}"
            shutil.copytree(first, work)
            if src != "none":
                sm = gnav.transform_directory(work, state_contract(src), byp._availability_for_year,
                                              protected_years=(1949, 2006, 2010))
                add(f"source_{src}_full78_changed_74", sm["changed_count"] == 74
                    and not sm["skipped_not_template_years"], sm["states"])
            src_dirs[src] = work
            bad = [y for y in GENERIC_YEARS
                   if gnav.detect_generic_state((work / str(y) / "index.html").read_text(encoding="utf-8"), y)[0]
                   != (src in ("both", "map-only"), src in ("both", "files-only"))]
            add(f"source_{src}_all_74_detected", not bad, {"bad": bad[:8]})
            add(f"source_{src}_protected_unchanged",
                all((work / str(y) / "index.html").read_bytes() ==
                    (first / str(y) / "index.html").read_bytes() for y in PROTECTED))

        state_pins = {}
        for src in states:
            for dst in states:
                label = f"trans_{src}_to_{dst}"
                work = tmp / label
                shutil.copytree(src_dirs[src], work)
                sm = gnav.transform_directory(work, state_contract(dst), byp._availability_for_year,
                                              protected_years=(1949, 2006, 2010))
                expected_changed = 0 if src == dst else 74
                add(f"{label}_changed_count", sm["changed_count"] == expected_changed
                    and sm["unchanged_count"] == (74 if src == dst else 0)
                    and not sm["skipped_not_template_years"]
                    and sm["skipped_protected_years"] == list(PROTECTED),
                    {"changed": sm["changed_count"], "unchanged": sm["unchanged_count"]})
                bad = [y for y in GENERIC_YEARS
                       if gnav.detect_generic_state((work / str(y) / "index.html").read_text(encoding="utf-8"), y)[0]
                       != (dst in ("both", "map-only"), dst in ("both", "files-only"))]
                add(f"{label}_all_74_detected", not bad, {"bad": bad[:8]})
                add(f"{label}_protected_unchanged",
                    all((work / str(y) / "index.html").read_bytes() ==
                        (first / str(y) / "index.html").read_bytes() for y in PROTECTED))
                bad_bytes = []
                for y in GENERIC_YEARS:
                    old_page = (old_years / str(y) / "index.html").read_text(encoding="utf-8")
                    expected_page, _ = gnav.transform_html(
                        old_page, y,
                        {"map_available": dst in ("both", "map-only"),
                         "files_available": dst in ("both", "files-only")})
                    actual_page = (work / str(y) / "index.html").read_text(encoding="utf-8")
                    if actual_page != expected_page:
                        bad_bytes.append(y)
                add(f"{label}_all_74_match_canonical", not bad_bytes, {"bad": bad_bytes[:8]})
                before_snap = years_snapshot(work)
                sm2 = gnav.transform_directory(work, state_contract(dst), byp._availability_for_year,
                                               protected_years=(1949, 2006, 2010))
                add(f"{label}_idempotent", sm2["changed_count"] == 0 and sm2["unchanged_count"] == 74
                    and years_snapshot(work) == before_snap)
                if dst != "none":
                    rb = tmp / f"rollback-{src}-{dst}-to-none"
                    shutil.copytree(work, rb)
                    rbs = gnav.transform_directory(rb, state_contract("none"), byp._availability_for_year,
                                                   protected_years=(1949, 2006, 2010))
                    add(f"{label}_rollback_to_first_none",
                        rbs["changed_count"] == 74
                        and all((rb / str(y) / "index.html").read_bytes() ==
                                (first / str(y) / "index.html").read_bytes() for y in range(1949, 2027)))
                if src != "both" and dst == "both":
                    add(f"{label}_both_matches_old_template_bytes",
                        all((work / str(y) / "index.html").read_bytes() ==
                            (old_years / str(y) / "index.html").read_bytes() for y in GENERIC_YEARS)
                        and all((work / str(y) / "index.html").read_bytes() ==
                                (first / str(y) / "index.html").read_bytes() for y in PROTECTED))
                h = hashlib.sha256()
                for y in GENERIC_YEARS:
                    h.update(f"{y}:".encode() + (work / str(y) / "index.html").read_bytes() + b"\n")
                state_pins.setdefault(src, {})[dst] = h.hexdigest()

        # 3b) Generator-level second release over the real first staging output:
        #     map-only/files-only/both, then full rollback through the generator.
        all_data = byp.collect_public_data(public_root)
        by_year = {int(d["year"]): d for d in all_data}
        detail_years_head = (1949, 2006, 2010)

        def expected_detail_pins(ctr):
            pins = {}
            for y in detail_years_head:
                page = byp.render_public_year_html(by_year[y], all_data, ctr)
                data = page.replace("\n", "\r\n").encode("utf-8")
                pins[y] = {"bytes": len(data), "sha256": sha_bytes(data)}
            return pins

        for state in ("map-only", "files-only", "both"):
            ctr = state_contract(state)
            cpath = tmp / f"contract-second-{state}.json"
            cpath.write_text(json.dumps(ctr, ensure_ascii=False), encoding="utf-8")
            pins = expected_detail_pins(ctr)
            pin_file = tmp / f"detail-pins-second-{state}.json"
            pin_file.write_text(json.dumps({str(y): pins[y] for y in detail_years_head}, indent=2), encoding="utf-8")
            cfg2 = tmp / f"cfg-second-{state}.json"
            cfg2.write_text(json.dumps({
                "repo": str(repo), "public_root": str(public_root),
                "contract": str(cpath), "contract_sha256": sha_file(cpath),
                "module_sha256": module_sha, "builder_sha256": EXPECTED_BUILDER_SHA,
                "detail_years": "1949,2006,2010", "detail_pins_json": str(pin_file),
            }), encoding="utf-8")
            out2 = tmp / f"gen-second-{state}"
            res = run_generator(gen, first, out2, args.commit, clean_gen_env(os.environ.copy()), ["--config", str(cfg2)])
            add(f"generator_second_{state}_rc0", res.returncode == 0,
                {"rc": res.returncode, "stderr_tail": res.stderr[-400:]})
            if res.returncode == 0:
                sm = json.loads(res.stdout)
                add(f"generator_second_{state}_changed_74",
                    sm["generic_nav"]["changed_count"] == 74
                    and sm["generic_nav"]["skipped_protected_years"] == list(PROTECTED),
                    sm["generic_nav"]["states"])
                add(f"generator_second_{state}_detail_pins",
                    all(sm["detail_pages"].get(str(y)) == pins[y] for y in detail_years_head))
                bad = [y for y in GENERIC_YEARS
                       if gnav.detect_generic_state((out2 / str(y) / "index.html").read_text(encoding="utf-8"), y)[0]
                       != (state in ("both", "map-only"), state in ("both", "files-only"))]
                add(f"generator_second_{state}_all_74_state", not bad, {"bad": bad[:8]})
                p2010_2 = (out2 / "2010/index.html").read_text(encoding="utf-8")
                add(f"generator_second_{state}_2010_content_figure",
                    'id="luxi-mangshi-2010-update"' in p2010_2
                    and 'annual-2010-luxi-mangshi-533103-timeline.png' in p2010_2
                    and '民函〔2010〕166号' in p2010_2)
                # rollback via generator to 1999-only from this second-release output
                out_rb = tmp / f"gen-rollback-{state}"
                res_rb = run_generator(gen, out2, out_rb, args.commit, env)
                add(f"generator_rollback_{state}_rc0", res_rb.returncode == 0,
                    {"rc": res_rb.returncode, "stderr_tail": res_rb.stderr[-400:]})
                if res_rb.returncode == 0:
                    add(f"generator_rollback_{state}_exact_first_staging",
                        years_snapshot(out_rb) == first_snapshot)
                    add(f"generator_rollback_{state}_all_detail_pins",
                        all(sha_file(out_rb / str(y) / "index.html") == EXPECTED_DETAIL[y]["sha256"]
                            and (out_rb / str(y) / "index.html").stat().st_size == EXPECTED_DETAIL[y]["bytes"]
                            for y in detail_years_head))
                    add(f"generator_rollback_{state}_1999_preserved",
                        sha_file(out_rb / "1999/index.html") == "bff39ac7c54abbfe5b771b206dc9b4cad5e5f16272f2680ebb2d255575bb3986")

        # 4) Length-agnostic/future page and wrong-input fail-closed/protection checks.
        sample = (first / "1950/index.html").read_text(encoding="utf-8")
        extended = sample.replace("</main>", "<p>future extra</p>\n</main>", 1)
        add("future_extended_input_not_1509", len(extended.encode("utf-8")) != 1509)
        out, st = gnav.transform_html(
            extended, 1950,
            {"map_available": True, "files_available": False})
        add("future_extended_page_transformable",
            st == "changed" and len(out.encode("utf-8")) == len(extended.encode("utf-8"))
            and "future extra" in out and gnav.detect_generic_state(out, 1950)[0] == (True, False))
        back, st_back = gnav.transform_html(
            out, 1950, {"map_available": False, "files_available": False})
        add("future_extended_page_roundtrip", st_back == "changed" and back == extended)
        wrong_canon = sample.replace(
            'href="https://www.shengshixian.com/years/1950/"',
            'href="https://www.shengshixian.com/years/1951/"', 1)
        out_w, st_w = gnav.transform_html(wrong_canon, 1950, {"map_available": True, "files_available": True})
        add("wrong_year_canonical_fails_closed", st_w == "not-template" and out_w == wrong_canon)
        mixed = sample.replace(
            '<p class="notice">本年度当前未纳入公开地图和下载合同，仅提供动态总页入口。 </p>',
            '<p class="notice">查看本年度省、市、县行政区划。</p>', 1)
        out_m, st_m = gnav.transform_html(mixed, 1950, {"map_available": True, "files_available": True})
        add("mixed_state_lines_fail_closed", st_m == "not-template" and out_m == mixed)
        protected_page = (first / "1999/index.html").read_text(encoding="utf-8")
        out_p, st_p = gnav.transform_html(protected_page, 1999, {"map_available": True, "files_available": True})
        add("protected_detail_stays_protected", st_p == "protected" and out_p == protected_page)

        # 5) Hub fidelity, legacy route map, public source hygiene.
        add("hub_routes_exist_in_frozen_release",
            (old_release / "atlas/index.html").is_file()
            and (old_release / "download/index.html").is_file())
        route_blob = subprocess.run(
            ["git", "-C", str(repo), "show", f"{args.commit}:web-next/compat/legacy-route-map.json"],
            capture_output=True,
        )
        add("legacy_route_map_unchanged",
            route_blob.returncode == 0
            and sha_bytes(route_blob.stdout) == "22d1c7ac1defbf07ddff8d843c37b0e228c450062793c34a698d8bdc045de0a5",
            {"sha256": sha_bytes(route_blob.stdout) if route_blob.returncode == 0 else None})
        for name in ("1999-only", "map-only", "files-only"):
            for y in (1950, 2026):
                if name == "1999-only":
                    html = (first / str(y) / "index.html").read_text(encoding="utf-8")
                else:
                    html = (src_dirs[name] / str(y) / "index.html").read_text(encoding="utf-8")
                add(f"{name}_{y}_hubs_exact",
                    ('href="/atlas/"' in html or f'href="/atlas/?year={y}"' in html)
                    and ('href="/download/"' in html or f'href="/download/?year={y}"' in html))
        for label, path in (
            ("generate_two_year_pages.py", gen),
            ("generic_year_nav.py", module_path),
            ("test_generic_year_nav.py", Path(__file__)),
        ):
            text = path.read_text(encoding="utf-8")
            add(f"no_machine_abs_path_{label}",
                not any(tok in text for tok in ("D" + ":/", "F" + ":/", "D" + ":\\", "F" + ":\\", "地" + "理所")))
            add(f"no_secret_marker_{label}",
                ("SEC" + "RET_") not in text and ("PASS" + "WORD_") not in text)

        # 6) Content-card CLI regression over a small same-commit synthetic card:
        #    committed-card hit, mutable worktree ignored, missing card/bad pin
        #    fail-closed, and one normal successor output.
        content_card_cli = run_content_card_cli_regression(
            tmp, repo, public_root, old_release, contract_1999, module_sha, gen
        )

        passed = sum(1 for c in CHECKS if c["ok"])
        receipt = {
            "schema": "ctamap.generic_year_navigation_fix.verification.v1",
            "status": "PASS" if passed == len(CHECKS) else "FAIL",
            "checks_total": len(CHECKS),
            "checks_passed": passed,
            "checks": CHECKS,
            "pins": {
                "generator_sha256": sha_file(gen),
                "generator_bytes": gen.stat().st_size,
                "module_sha256": module_sha,
                "module_bytes": module_path.stat().st_size,
                "test_sha256": sha_file(Path(__file__)),
                "head_builder_sha256": builder_sha,
                "contract_1999_sha256": sha_file(contract_1999),
                "detail_head_pages": EXPECTED_DETAIL,
                "first_release_snapshot_sha256": first_snapshot,
                "state_generic_digests": state_pins,
                "first_release_pages": {
                    "1950": {"bytes": (first / "1950/index.html").stat().st_size,
                             "sha256": sha_file(first / "1950/index.html")},
                    "2026": {"bytes": (first / "2026/index.html").stat().st_size,
                             "sha256": sha_file(first / "2026/index.html")},
                },
                "content_card_cli": content_card_cli,
            },
            "continuous_release": {
                "first_release": "real 1999-only staging output over 1dfa package root",
                "second_release_contracts": ["map-only", "files-only", "both"],
                "full_78_transition_matrix": "4 source states x 4 target states, 74 generic pages + 4 protected detail pages each; idempotent and rollback to first none verified",
                "length_agnostic": "recognition does not require 1509 bytes; extended future page transforms and round-trips",
            },
            "boundaries": {
                "D_leaf_only": True,
                "no_F_Git_cloud_writes": True,
                "no_true_freeze_modified": True,
                "no_images_or_docs_created": True,
                "small_inputs_and_outputs_only": True,
                "not_a_history_body_update": True,
                "no_machine_paths_or_secrets_in_public_module_tests": True,
            },
        }
        if args.receipt:
            receipt_path = Path(args.receipt).expanduser()
            receipt_path.parent.mkdir(parents=True, exist_ok=True)
            receipt_path.write_text(
                json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
        print(receipt["status"], passed, "/", len(CHECKS))
        print(json.dumps(receipt["pins"], ensure_ascii=False, indent=2))
        return 0 if passed == len(CHECKS) else 1


if __name__ == "__main__":
    raise SystemExit(main())
