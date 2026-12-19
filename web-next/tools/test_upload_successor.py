#!/usr/bin/env python3
"""Offline synthetic drills for web-next/tools/upload_annual.py.

Run from the standard tool directory (with upload_annual.py alongside):
  CTAMAP_TEST_WORK_DIR=<explicit work dir> python -B test_upload_successor.py
Uses only local fake R2 transport, synthetic bytes, and CTAMAP_TEST_WORK_DIR.
No network, credentials, cloud writes, real ZIPs, or system-temp fallback.
"""
import ast
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
CANDIDATE = HERE / "upload_annual.py"
ENV_KEY = "ANNUAL_DOWNLOADS_INDEX_KEY"
ENV_PIN = "ANNUAL_DOWNLOADS_INDEX_SHA256"


def sha_bytes(data):
    return hashlib.sha256(data).hexdigest()


def load_candidate():
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location("candidate_upload_annual", CANDIDATE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def explicit_work_root():
    raw = os.environ.get("CTAMAP_TEST_WORK_DIR", "").strip()
    if not raw:
        raise RuntimeError("CTAMAP_TEST_WORK_DIR must be set explicitly to a work directory")
    root = Path(raw)
    if not root.is_absolute():
        raise RuntimeError("CTAMAP_TEST_WORK_DIR must be absolute")
    resolved = root.resolve()
    resolved.mkdir(parents=True, exist_ok=True)
    return resolved


def make_fixture(root, *, rollback_pin=None, rollback_key="native-annual/index.json"):
    source = root / "source"
    (source / "downloads").mkdir(parents=True, exist_ok=True)
    (source / "annual-formats" / "2000").mkdir(parents=True, exist_ok=True)

    old_index_bytes = b'{"schemaVersion":1,"years":[1999],"fixture":"old-default-index"}'
    old_data_rel = "downloads/1999-data.gpkg"
    old_data_bytes = b"SYNTHETIC-1999-DATA-REUSED"
    new1_rel = "downloads/2000-data.gpkg"
    new1_bytes = b"SYNTHETIC-2000-DATA-ALPHA"
    new2_rel = "annual-formats/2000/shp.zip"
    new2_bytes = b"SYNTHETIC-2000-SHP-BETA"
    new_index_bytes = b'{"schemaVersion":1,"years":[1999,2000],"fixture":"immutable-gen2-index"}'

    (source / old_data_rel).write_bytes(old_data_bytes)
    (source / new1_rel).write_bytes(new1_bytes)
    (source / new2_rel).write_bytes(new2_bytes)
    (source / "index.json").write_bytes(new_index_bytes)

    old_index_key = "native-annual/index.json"
    new_index_key = "native-annual/indexes/gen2-2000.json"
    objects = []
    for kind, rel, data in (
        ("whole_gpkg_1999_reused", old_data_rel, old_data_bytes),
        ("whole_gpkg_2000_new", new1_rel, new1_bytes),
        ("whole_format_shp_2000_new", new2_rel, new2_bytes),
    ):
        objects.append({
            "kind": kind,
            "relative_key": rel,
            "r2_key": "native-annual/" + rel,
            "bytes": len(data),
            "sha256": sha_bytes(data),
        })
    retained = [{
        "kind": "legacy_default_index",
        "r2_key": old_index_key,
        "bytes": len(old_index_bytes),
        "sha256": sha_bytes(old_index_bytes),
    }]
    expected_count = len(objects) + 1 + len(retained)
    rollback_pin = sha_bytes(old_index_bytes) if rollback_pin is None else rollback_pin
    contract = {
        "schema": "ctamap.annual-immutable.upload-contract.v1",
        "created_local": "2026-12-20",
        "status": "synthetic_fixture_only",
        "bucket": "fixture-annual-bucket",
        "objects": objects,
        "retained_objects": retained,
        "index_object": {
            "r2_key": new_index_key,
            "bytes": len(new_index_bytes),
            "sha256": sha_bytes(new_index_bytes),
        },
        "expected_bucket_objects_after_upload": expected_count,
        "expected_total_bytes": sum(x["bytes"] for x in objects) + len(new_index_bytes) + len(old_index_bytes),
        "project_config": {
            "enable": {
                ENV_KEY: new_index_key,
                ENV_PIN: sha_bytes(new_index_bytes),
            },
            "rollback": {
                ENV_KEY: rollback_key,
                ENV_PIN: rollback_pin,
            },
        },
    }
    contract_path = root / "contract.json"
    contract_path.write_text(json.dumps(contract, ensure_ascii=True, indent=2), encoding="utf-8")
    acceptance_path = root / "acceptance.json"
    acceptance_path.write_text(json.dumps({"ok": True, "fixture": "synthetic"}), encoding="utf-8")
    return {
        "root": root,
        "source": source,
        "contract": contract,
        "contract_path": contract_path,
        "contract_sha": hashlib.sha256(contract_path.read_bytes()).hexdigest(),
        "acceptance_path": acceptance_path,
        "acceptance_sha": hashlib.sha256(acceptance_path.read_bytes()).hexdigest(),
        "old_index_key": old_index_key,
        "old_index_bytes": old_index_bytes,
        "old_index_sha": sha_bytes(old_index_bytes),
        "old_data_key": "native-annual/" + old_data_rel,
        "old_data_bytes": old_data_bytes,
        "new_data_keys": ["native-annual/" + new1_rel, "native-annual/" + new2_rel],
        "new_data_bytes": {"native-annual/" + new1_rel: new1_bytes, "native-annual/" + new2_rel: new2_bytes},
        "new_index_key": new_index_key,
        "new_index_bytes": new_index_bytes,
        "new_index_sha": sha_bytes(new_index_bytes),
    }


def initial_remote(fx, *, include_new_data=False, include_new_index=False):
    store = {
        fx["old_index_key"]: fx["old_index_bytes"],
        fx["old_data_key"]: fx["old_data_bytes"],
    }
    if include_new_data:
        store.update(fx["new_data_bytes"])
    if include_new_index:
        store[fx["new_index_key"]] = fx["new_index_bytes"]
    return store


class FakeClient:
    """Fake R2 transport modeling conditional If-None-Match: * create-only PUT."""
    def __init__(self, store, calls, *, race_key=None, unknown_key=None, script=None):
        self.store = store
        self.calls = calls
        self.race_key = race_key
        self.raced = False
        self.race_overwrote = False
        self.unknown_key = unknown_key
        self.unknown_fired = False
        self.unknown_stored = False
        self.script = script or {}

    def _result(self, status):
        kind_map = {412: "precondition_failed", 409: "conditional_conflict",
                    404: "not_found", 403: "auth_error"}
        kind = kind_map.get(status, "timeout" if status is None else "unknown")
        return {"ok": False, "http": status, "kind": kind, "aws_code": str(status),
                "retryable": kind != "auth_error", "ms": 1, "etag": None}

    def list_objects(self):
        self.calls.append({"op": "list", "key": None})
        return {k: {"key": k, "size": len(v), "etag": hashlib.md5(v).hexdigest()}
                for k, v in self.store.items()}

    def get_digest(self, key):
        self.calls.append({"op": "get", "key": key})
        if key not in self.store:
            return {"http": 404, "ms": 0, "bytes": None, "sha256": None}
        data = self.store[key]
        return {"http": 200, "ms": 0, "bytes": len(data), "sha256": sha_bytes(data)}

    def put_object(self, key, data, ctype):
        self.calls.append({"op": "put", "key": key, "bytes": len(data), "ctype": ctype})
        if self.race_key == key and not self.raced:
            self.raced = True
            self.store[key] = b"CONCURRENT-WRITER-CONFLICT"
            return self._result(412)
        pending = self.script.get(key)
        if pending:
            action = pending.pop(0)
            if action["kind"] == "status_store":
                self.store[key] = bytes(data)
                return self._result(action["status"])
            if action["kind"] == "status_absent":
                return self._result(action["status"])
            if action["kind"] == "status_store_conflict":
                self.store[key] = action["bytes"]
                return self._result(action["status"])
        if key in self.store:
            return self._result(412)
        self.store[key] = bytes(data)
        if self.unknown_key == key and not self.unknown_fired:
            self.unknown_fired = True
            self.unknown_stored = True
            return self._result(None)
        return {"ok": True, "http": 200, "kind": "ok", "retryable": False,
                "ms": 1, "etag": hashlib.md5(data).hexdigest()}


def run_main(mod, args, client):
    old_client, old_transport, old_env = mod.Client, mod.AwsCliTransport, mod.load_env
    mod.Client = lambda acct, token: client
    mod.AwsCliTransport = lambda *a, **k: client
    mod.load_env = lambda: {"CLOUDFLARE_ACCOUNT_ID": "fixture-account", "CLOUDFLARE_API_TOKEN": "fixture-token"}
    old_argv = sys.argv
    mod.sys.argv = ["upload_annual.py"] + list(args)
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            rc = mod.main()
    finally:
        mod.sys.argv = old_argv
        mod.Client, mod.AwsCliTransport, mod.load_env = old_client, old_transport, old_env
    lines = [x for x in buf.getvalue().strip().splitlines() if x.strip()]
    payload = json.loads(lines[-1]) if lines else None
    return rc, payload, lines


def common_args(fx, work, extra=()):
    return [
        "--contract", str(fx["contract_path"]),
        "--contract-sha256", fx["contract_sha"],
        "--acceptance", str(fx["acceptance_path"]),
        "--acceptance-sha256", fx["acceptance_sha"],
        "--source-root", str(fx["source"]),
        "--progress", str(work / "progress.json"),
        "--log", str(work / "upload.log"),
        "--lock", str(work / "lock"),
        "--env-file", str(work / "env.placeholder"),
        "--bucket", "fixture-annual-bucket",
        "--endpoint-url", "https://fixture-account.r2.cloudflarestorage.com",
        "--aws-cli-json", json.dumps([sys.executable]),
        "--project-config-out", str(work / "project-config.json"),
        *extra,
    ]


def main():
    mod = load_candidate()
    src_text = CANDIDATE.read_text(encoding="utf-8")
    ast.parse(src_text, filename=str(CANDIDATE))
    work_root = explicit_work_root()
    tmp_root = Path(tempfile.mkdtemp(prefix="upload-successor-", dir=str(work_root)))
    checks = {}
    details = {}
    try:
        globals_to_check = ("ENV_PATH", "CONTRACT", "CONTRACT_SHA", "ACCEPT", "ACCEPT_SHA",
                            "SOURCE_ROOT", "BUCKET", "PROGRESS", "LOG", "LOCK",
                            "ENDPOINT_URL", "AWS_CLI_JSON")
        checks["no_embedded_defaults"] = (
            all(getattr(mod, name, None) is None for name in globals_to_check)
            and not hasattr(mod, "LEAF")
        )
        forbidden_literals = ("D:/", "D:\\", "ctamap-native-annual-prod", "cloudflare.env", "os.environ", "getenv(")
        checks["no_private_path_or_real_bucket_literal"] = all(
            token not in src_text for token in forbidden_literals
        )
        old_argv = sys.argv
        mod.sys.argv = ["upload_annual.py"]
        missing_rc = 0
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                mod.main()
        except SystemExit as exc:
            missing_rc = exc.code
        finally:
            mod.sys.argv = old_argv
        checks["missing_required_flags_rejected"] = missing_rc == 2

        legacy_contract = {
            "schema": "ctamap.annual-1999.upload-contract.v1",
            "objects": [{
                "kind": "whole_gpkg_1999",
                "relative_key": "downloads/1999-data.gpkg",
                "r2_key": "native-annual/downloads/1999-data.gpkg",
                "bytes": 12,
                "sha256": "a" * 64,
            }],
            "index_object": {
                "r2_key": "native-annual/index.json",
                "bytes": 8,
                "sha256": "b" * 64,
            },
            "expected_bucket_objects_after_upload": 2,
        }
        legacy_model = mod.validate_contract(legacy_contract, "fixture-annual-bucket")
        checks["legacy_contract_valid"] = (
            legacy_model["successor"] is False
            and len(legacy_model["expected"]) == 2
            and legacy_model["index"]["r2_key"] == "native-annual/index.json"
            and legacy_model["project_config"] is None
        )

        # 1) New objects + index key last + byte readbacks + project key/pin.
        work = tmp_root / "scenario1"
        work.mkdir()
        fx = make_fixture(work)
        store = initial_remote(fx)
        calls = []
        rc, out, _ = run_main(mod, common_args(fx, work), FakeClient(store, calls))
        puts = [c["key"] for c in calls if c["op"] == "put"]
        gets = [c["key"] for c in calls if c["op"] == "get"]
        log_lines = [json.loads(x) for x in (work / "upload.log").read_text(encoding="utf-8").splitlines()]
        put_events = [i for i, x in enumerate(log_lines) if x.get("event") == "put_start"]
        index_put_event = next((i for i, x in enumerate(log_lines) if x.get("event") == "index_put_start"), None)
        last_put_event = max(put_events) if put_events else None
        cfg = json.loads((work / "project-config.json").read_text(encoding="utf-8"))
        checks["scenario1_ok"] = rc == 0 and out and out.get("ok") is True
        checks["scenario1_index_last"] = (
            puts and puts[-1] == fx["new_index_key"]
            and index_put_event is not None and last_put_event is not None
            and index_put_event > last_put_event
        )
        checks["scenario1_reused_old_readback"] = (
            fx["old_index_key"] in gets and fx["old_data_key"] in gets
            and fx["old_index_key"] not in puts and fx["old_data_key"] not in puts
        )
        checks["scenario1_project_config_enable_rollback"] = (
            cfg.get("enable") == {ENV_KEY: fx["new_index_key"], ENV_PIN: fx["new_index_sha"]}
            and cfg.get("rollback") == {ENV_KEY: fx["old_index_key"], ENV_PIN: fx["old_index_sha"]}
            and cfg.get("rollback_index", {}).get("readback_sha256") == fx["old_index_sha"]
            and cfg.get("index", {}).get("readback_sha256") == fx["new_index_sha"]
        )
        checks["scenario1_old_bytes_unchanged"] = (
            store[fx["old_index_key"]] == fx["old_index_bytes"]
            and store[fx["old_data_key"]] == fx["old_data_bytes"]
        )
        details["scenario1"] = {
            "rc": rc, "ok": out.get("ok") if out else None,
            "puts": len(puts), "index_last": puts[-1] if puts else None,
            "reused_existing": out.get("reused_existing") if out else None,
            "project_config_enable": cfg.get("enable"),
            "project_config_rollback": cfg.get("rollback"),
        }

        # 2) Existing valid keys with same SHA are truly GET-readback reused (no PUT).
        work = tmp_root / "scenario2"
        work.mkdir()
        fx = make_fixture(work)
        store = initial_remote(fx, include_new_data=True, include_new_index=True)
        before = dict(store)
        calls = []
        rc, out, _ = run_main(mod, common_args(fx, work), FakeClient(store, calls))
        puts = [c["key"] for c in calls if c["op"] == "put"]
        gets = [c["key"] for c in calls if c["op"] == "get"]
        checks["scenario2_ok"] = rc == 0 and out and out.get("ok") is True
        checks["scenario2_zero_puts"] = len(puts) == 0
        checks["scenario2_all_existing_readback"] = set(before).issubset(set(gets)) and out.get("reused_existing") == len(before)
        checks["scenario2_index_reused"] = out.get("index_action") == "reused"
        checks["scenario2_store_unchanged"] = store == before

        # 3) Existing same-key conflicts rejected without overwrite.
        work = tmp_root / "scenario3"
        work.mkdir()
        fx = make_fixture(work)
        store = initial_remote(fx)
        conflict_key = fx["new_data_keys"][0]
        store[conflict_key] = b"X" * len(fx["new_data_bytes"][conflict_key])
        before = dict(store)
        calls = []
        rc, out, _ = run_main(mod, common_args(fx, work), FakeClient(store, calls))
        puts = [c["key"] for c in calls if c["op"] == "put"]
        checks["scenario3_conflict_rejected"] = rc == 3 and out and out.get("error") == "existing_sha_conflict"
        checks["scenario3_no_overwrite"] = len(puts) == 0 and store == before

        work = tmp_root / "scenario3b"
        work.mkdir()
        fx = make_fixture(work)
        store = initial_remote(fx)
        store[fx["new_index_key"]] = b"DIFFERENT-INDEX"
        before = dict(store)
        calls = []
        rc, out, _ = run_main(mod, common_args(fx, work), FakeClient(store, calls))
        puts = [c["key"] for c in calls if c["op"] == "put"]
        checks["scenario3b_index_conflict_rejected"] = rc == 3 and out and out.get("error") == "existing_size_conflict"
        checks["scenario3b_no_overwrite"] = len(puts) == 0 and store == before

        # 4) Resume with --limit, strict progress binding, no duplicate PUTs.
        work = tmp_root / "scenario4"
        work.mkdir()
        fx = make_fixture(work)
        store = initial_remote(fx)
        calls = []
        rc, out, _ = run_main(mod, common_args(fx, work, ["--limit", "1"]), FakeClient(store, calls))
        first_puts = [c["key"] for c in calls if c["op"] == "put"]
        checks["scenario4_limit_resume_ready"] = (
            rc == 0 and out and out.get("mode") == "limit_reached"
            and len(first_puts) == 1 and fx["new_index_key"] not in store
        )
        progress_path = work / "progress.json"
        good_progress = progress_path.read_text(encoding="utf-8")
        bad_progress = json.loads(good_progress)
        bad_progress["contract_sha256"] = "0" * 64
        progress_path.write_text(json.dumps(bad_progress), encoding="utf-8")
        calls_bad = []
        before_bad = dict(store)
        rc_bad, out_bad, _ = run_main(mod, common_args(fx, work), FakeClient(store, calls_bad))
        checks["scenario4_progress_contract_strict"] = (
            rc_bad == 2 and out_bad and out_bad.get("error") == "progress_contract_mismatch"
            and len([c for c in calls_bad if c["op"] == "put"]) == 0 and store == before_bad
        )
        progress_path.write_text(good_progress, encoding="utf-8")
        calls2 = []
        rc2, out2, _ = run_main(mod, common_args(fx, work), FakeClient(store, calls2))
        second_puts = [c["key"] for c in calls2 if c["op"] == "put"]
        checks["scenario4_resume_complete"] = (
            rc2 == 0 and out2 and out2.get("ok") is True
            and len(first_puts) + len(second_puts) == 3
            and second_puts[-1] == fx["new_index_key"]
            and len(set(first_puts + second_puts)) == 3
        )
        progress_final = json.loads(progress_path.read_text(encoding="utf-8"))
        checks["scenario4_progress_final_complete"] = (
            progress_final.get("complete") is True
            and progress_final.get("final", {}).get("reused_existing", 0) >= 2
        )

        # 5) Rollback config strict checks.
        work = tmp_root / "scenario5"
        work.mkdir()
        fx_bad = make_fixture(work, rollback_pin="0" * 64)
        store = initial_remote(fx_bad)
        calls = []
        rc, out, _ = run_main(mod, common_args(fx_bad, work), FakeClient(store, calls))
        checks["scenario5_rollback_pin_contract_rejected"] = (
            rc == 2 and out and out.get("error") == "project_config_rollback_mismatch"
            and len([c for c in calls if c["op"] == "put"]) == 0
        )
        work2 = tmp_root / "scenario5b"
        work2.mkdir()
        fx2 = make_fixture(work2)
        store2 = initial_remote(fx2)
        store2.pop(fx2["old_index_key"])
        before2 = dict(store2)
        calls2 = []
        rc2, out2, _ = run_main(mod, common_args(fx2, work2), FakeClient(store2, calls2))
        checks["scenario5_retained_rollback_index_required"] = (
            rc2 == 3 and out2 and out2.get("error") == "retained_missing"
            and len([c for c in calls2 if c["op"] == "put"]) == 0 and store2 == before2
        )

        # 6) Completed rerun is idempotent/reused (no PUTs on second run).
        work = tmp_root / "scenario6"
        work.mkdir()
        fx = make_fixture(work)
        store = initial_remote(fx)
        calls = []
        rc, out, _ = run_main(mod, common_args(fx, work), FakeClient(store, calls))
        calls_again = []
        rc_again, out_again, _ = run_main(mod, common_args(fx, work), FakeClient(store, calls_again))
        checks["scenario6_rerun_reused_no_puts"] = (
            rc == 0 and rc_again == 0
            and out_again and out_again.get("ok") is True
            and out_again.get("uploaded_this_run") == 0
            and len([c for c in calls_again if c["op"] == "put"]) == 0
        )

        # 7) Real AWS CLI S3 transport: command carries --if-none-match * and classifies outcomes.
        fake_aws = tmp_root / "fake_aws_cli.py"
        fake_script = r"""import json, os, sys, time
args = sys.argv[1:]
log = os.environ.get("CTAMAP_FAKE_AWS_LOG")
if log:
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(args) + "\n")
mode = os.environ.get("CTAMAP_FAKE_AWS_MODE", "ok")
if mode == "ok":
    print(json.dumps({"ETag": '"fixture-etag"'}))
elif mode == "sleep":
    time.sleep(1)
elif mode == "precondition":
    sys.stderr.write("An error occurred (PreconditionFailed) when calling the PutObject operation: Precondition Failed")
    raise SystemExit(1)
elif mode == "conflict":
    sys.stderr.write("An error occurred (ConditionalRequestConflict) when calling the PutObject operation: conflict")
    raise SystemExit(1)
elif mode == "timeout":
    sys.stderr.write("Read timeout on endpoint URL: synthetic")
    raise SystemExit(1)
elif mode == "notfound":
    sys.stderr.write("An error occurred (NoSuchKey) when calling the PutObject operation: missing")
    raise SystemExit(1)
elif mode == "auth":
    sys.stderr.write("An error occurred (AccessDenied) when calling the PutObject operation: denied")
    raise SystemExit(1)
else:
    sys.stderr.write("An error occurred (InternalError) when calling the PutObject operation: unknown")
    raise SystemExit(1)
"""
        fake_aws.write_text(fake_script, encoding="utf-8")
        fake_log = tmp_root / "fake_aws.log"
        checks["rest_client_has_no_unconditional_put"] = (
            not hasattr(mod.Client("fixture-account", "fixture-token"), "put_bytes")
        )
        transport = mod.AwsCliTransport(
            [sys.executable, "-I", "-B", str(fake_aws)], "fixture-annual-bucket",
            "https://fixture-account.r2.cloudflarestorage.com", tmp_root, timeout=3)
        env_before = dict(os.environ)
        try:
            os.environ["CTAMAP_FAKE_AWS_LOG"] = str(fake_log)
            os.environ["CTAMAP_FAKE_AWS_MODE"] = "ok"
            t_ok = transport.put_object(fx["new_index_key"], b"abc", "application/json")
            logged = json.loads(fake_log.read_text(encoding="utf-8").strip().splitlines()[-1])
            check_args = {
                "s3api": "s3api" in logged,
                "put-object": "put-object" in logged,
                "if-none-match": "--if-none-match" in logged,
                "star": "*" in logged,
                "bucket": "fixture-annual-bucket" in logged,
                "endpoint": "https://fixture-account.r2.cloudflarestorage.com" in logged,
                "key": fx["new_index_key"] in logged,
                "body": "--body" in logged,
            }
            checks["real_s3_cli_command_includes_if_none_match_star"] = (
                t_ok.get("ok") is True and t_ok.get("http") == 200 and all(check_args.values())
            )
            safe_logged = ["<body-path>" if idx > 0 and logged[idx - 1] == "--body" else arg
                           for idx, arg in enumerate(logged)]
            details["real_s3_cli_command"] = {"logged_args": safe_logged, "checks": check_args}
            mode_expected = {
                "precondition": (412, "precondition_failed", True),
                "conflict": (409, "conditional_conflict", True),
                "timeout": (None, "timeout", True),
                "notfound": (404, "not_found", True),
                "auth": (403, "auth_error", False),
                "unknown": (None, "unknown", True),
            }
            mode_results = {}
            for mode, (exp_http, exp_kind, exp_retry) in mode_expected.items():
                os.environ["CTAMAP_FAKE_AWS_MODE"] = mode
                mres = transport.put_object(fx["new_index_key"], b"abc", "application/json")
                mode_results[mode] = {"http": mres.get("http"), "kind": mres.get("kind"),
                                      "retryable": mres.get("retryable")}
                checks[f"real_s3_cli_classify_{mode}"] = (
                    mres.get("http") == exp_http and mres.get("kind") == exp_kind
                    and mres.get("retryable") is exp_retry
                )
            os.environ["CTAMAP_FAKE_AWS_MODE"] = "sleep"
            timeout_transport = mod.AwsCliTransport(
                [sys.executable, "-I", "-B", str(fake_aws)], "fixture-annual-bucket",
                "https://fixture-account.r2.cloudflarestorage.com", tmp_root, timeout=0.2)
            t_timeout = timeout_transport.put_object(fx["new_index_key"], b"abc", "application/json")
            checks["real_s3_cli_process_timeout_ambiguous"] = (
                t_timeout.get("http") is None and t_timeout.get("kind") == "timeout"
                and t_timeout.get("retryable") is True
            )
            details["real_s3_cli_modes"] = mode_results
            checks["endpoint_account_mismatch_rejected"] = False
            try:
                mod.validate_endpoint_for_account("https://other.r2.cloudflarestorage.com", "fixture-account")
            except ValueError as exc:
                checks["endpoint_account_mismatch_rejected"] = str(exc) == "endpoint_account_mismatch"
        finally:
            os.environ.clear()
            os.environ.update(env_before)

        # 8) Concurrent writer after list is rejected by 412/no-overwrite + GET conflict.
        work = tmp_root / "scenario8_race"
        work.mkdir()
        fxr = make_fixture(work)
        storer = initial_remote(fxr)
        race_key = fxr["new_data_keys"][0]
        callsr = []
        race_client = FakeClient(storer, callsr, race_key=race_key)
        rcr, outr, _ = run_main(mod, common_args(fxr, work), race_client)
        checks["scenario8_race_no_overwrite"] = (
            race_client.raced is True
            and storer.get(race_key) == b"CONCURRENT-WRITER-CONFLICT"
            and rcr == 3 and outr and outr.get("error") in ("existing_sha_conflict", "existing_size_conflict")
            and len([c for c in callsr if c["op"] == "put" and c["key"] == race_key]) == 1
        )
        checks["scenario8_race_get_reconcile"] = any(
            c["op"] == "get" and c["key"] == race_key for c in callsr
        )

        # 9) Unknown PUT (http None) landed object: GET first, reuse, complete.
        work = tmp_root / "scenario9_unknown"
        work.mkdir()
        fxu = make_fixture(work)
        storeu = initial_remote(fxu)
        unknown_key = fxu["new_data_keys"][0]
        callsu = []
        unknown_client = FakeClient(storeu, callsu, unknown_key=unknown_key)
        rcu, outu, _ = run_main(mod, common_args(fxu, work), unknown_client)
        put_idx = next(i for i, c in enumerate(callsu) if c["op"] == "put" and c["key"] == unknown_key)
        gets_after = [c for c in callsu[put_idx + 1:] if c["op"] == "get" and c["key"] == unknown_key]
        prog_u = json.loads((work / "progress.json").read_text(encoding="utf-8"))
        rec_u = prog_u.get("objects", {}).get(unknown_key, {})
        checks["scenario9_unknown_put_get_first_reuse"] = (
            unknown_client.unknown_stored is True
            and bool(gets_after)
            and rcu == 0 and outu and outu.get("ok") is True
            and storeu[unknown_key] == fxu["new_data_bytes"][unknown_key]
            and len([c for c in callsu if c["op"] == "put" and c["key"] == unknown_key]) == 1
            and rec_u.get("status") == "existing_verified"
            and rec_u.get("put_reason") == "put_unknown_existing_same"
        )

        # 10) Return-code matrix: 409/500 landed reuse; 409 different reject;
        # unknown absent bounded retry; persistent 404 bounded retry exhausted.
        def status_scenario(name, key_kind, actions, expect_ok, expect_error=None):
            w = tmp_root / ("status_" + name)
            w.mkdir()
            f = make_fixture(w)
            st = initial_remote(f)
            key = f["new_data_keys"][0] if key_kind == "data" else f["new_index_key"]
            calls_s = []
            script = {key: list(actions)}
            cl = FakeClient(st, calls_s, script=script)
            r, o, _ = run_main(mod, common_args(f, w), cl)
            puts_s = [c for c in calls_s if c["op"] == "put" and c["key"] == key]
            return {
                "rc": r, "ok": o.get("ok") if o else None, "error": o.get("error") if o else None,
                "puts_for_key": len(puts_s), "store_value": st.get(key),
                "expected_key": key, "fixture": f, "store": st,
                "ok_match": (r == 0 and o and o.get("ok") is True) if expect_ok else (r == 3 and o and o.get("error") == expect_error),
            }

        # 409 landed same content -> GET readback reuse, one PUT.
        f409 = make_fixture(tmp_root / "s409tmp") if False else None
        # build individual to keep fixture paths unique
        w = tmp_root / "status_409_same"
        w.mkdir(); f = make_fixture(w); st = initial_remote(f); calls_s = []
        k = f["new_data_keys"][0]
        cl = FakeClient(st, calls_s, script={k: [{"kind": "status_store_conflict", "status": 409, "bytes": f["new_data_bytes"][k]}]})
        r, o, _ = run_main(mod, common_args(f, w), cl)
        checks["status_409_same_content_reused"] = (
            r == 0 and o and o.get("ok") is True
            and len([c for c in calls_s if c["op"] == "put" and c["key"] == k]) == 1
            and st[k] == f["new_data_bytes"][k]
        )

        w = tmp_root / "status_409_conflict"
        w.mkdir(); f = make_fixture(w); st = initial_remote(f); calls_s = []
        k = f["new_data_keys"][0]; conflict_bytes = b"Z" * len(f["new_data_bytes"][k])
        cl = FakeClient(st, calls_s, script={k: [{"kind": "status_store_conflict", "status": 409, "bytes": conflict_bytes}]})
        r, o, _ = run_main(mod, common_args(f, w), cl)
        checks["status_409_conflict_rejected_no_overwrite"] = (
            r == 3 and o and o.get("error") == "existing_sha_conflict"
            and len([c for c in calls_s if c["op"] == "put" and c["key"] == k]) == 1
            and st[k] == conflict_bytes
        )

        w = tmp_root / "status_500_landed"
        w.mkdir(); f = make_fixture(w); st = initial_remote(f); calls_s = []
        k = f["new_data_keys"][0]
        cl = FakeClient(st, calls_s, script={k: [{"kind": "status_store", "status": 500}]})
        r, o, _ = run_main(mod, common_args(f, w), cl)
        checks["status_500_landed_reused"] = (
            r == 0 and o and o.get("ok") is True
            and len([c for c in calls_s if c["op"] == "put" and c["key"] == k]) == 1
            and st[k] == f["new_data_bytes"][k]
        )

        w = tmp_root / "status_unknown_absent_retry"
        w.mkdir(); f = make_fixture(w); st = initial_remote(f); calls_s = []
        k = f["new_data_keys"][0]
        cl = FakeClient(st, calls_s, script={k: [{"kind": "status_absent", "status": None}]})
        r, o, _ = run_main(mod, common_args(f, w), cl)
        checks["status_unknown_absent_bounded_retry"] = (
            r == 0 and o and o.get("ok") is True
            and len([c for c in calls_s if c["op"] == "put" and c["key"] == k]) == 2
            and st[k] == f["new_data_bytes"][k]
        )

        w = tmp_root / "status_404_exhausted"
        w.mkdir(); f = make_fixture(w); st = initial_remote(f); calls_s = []
        k = f["new_data_keys"][0]
        cl = FakeClient(st, calls_s, script={k: [{"kind": "status_absent", "status": 404} for _ in range(mod.PUT_MAX_ATTEMPTS)]})
        r, o, _ = run_main(mod, common_args(f, w), cl)
        checks["status_404_bounded_retry_exhausted"] = (
            r == 3 and o and o.get("error") == "put_not_found_retries_exhausted"
            and len([c for c in calls_s if c["op"] == "put" and c["key"] == k]) == mod.PUT_MAX_ATTEMPTS
            and k not in st
        )

        # 10b) Reconcile GET failure after ambiguous PUT fails closed without blind retry.
        class GetFailClient(FakeClient):
            def get_digest(self, key):
                if key == self.fail_key and not self.failed:
                    self.failed = True
                    self.calls.append({"op": "get", "key": key})
                    return {"http": None, "ms": 0, "bytes": None, "sha256": None}
                return super().get_digest(key)

        w = tmp_root / "status_get_fail"
        w.mkdir(); f = make_fixture(w); st = initial_remote(f); calls_s = []
        k = f["new_data_keys"][0]
        cl = GetFailClient(st, calls_s, script={k: [{"kind": "status_absent", "status": None}]})
        cl.fail_key = k
        cl.failed = False
        r, o, _ = run_main(mod, common_args(f, w), cl)
        checks["status_get_failure_fail_closed_no_retry"] = (
            r == 3 and o and o.get("error") == "put_outcome_unknown"
            and len([c for c in calls_s if c["op"] == "put" and c["key"] == k]) == 1
            and k not in st
        )

        # 11) Exported on-disk result carries explicit checks count only.
        checks["ok"] = all(checks.values())
        print(json.dumps({"ok": checks["ok"], "checks": checks, "details": details}, ensure_ascii=False, sort_keys=True))
        return 0 if checks["ok"] else 1
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
