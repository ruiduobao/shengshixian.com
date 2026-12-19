#!/usr/bin/env python3
"""Resumable single-worker upload of annual download objects to an explicitly supplied private bucket.
All paths, pins, and bucket names are required CLI arguments; no local defaults are embedded.
Legacy contract (ctamap.annual-1999.upload-contract.v1) keeps the exact 1999 object flow with
native-annual/index.json last. Successor contract (ctamap.annual-immutable.upload-contract.v1)
adds new immutable objects, uploads the immutable index key last with real GET byte/SHA readbacks,
reuses already-valid same-SHA objects only after readback, rejects overwrite, resumes with strict
contract/bucket/schema binding, and emits the verified project key/pin enable + rollback plan.
No public domain and no project config mutation (sole cloud writer applies the emitted plan).
"""
import argparse, hashlib, json, os, re, shlex, ssl, subprocess, sys, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timezone
from os import environ as _os_environ
from pathlib import Path

ENV_PATH = None
CONTRACT = None
CONTRACT_SHA = None
ACCEPT = None
ACCEPT_SHA = None
SOURCE_ROOT = None
BUCKET = None
PROGRESS = None
LOG = None
LOCK = None
ENDPOINT_URL = None
AWS_CLI_JSON = None

LEGACY_CONTRACT_SCHEMA = "ctamap.annual-1999.upload-contract.v1"
SUCCESSOR_CONTRACT_SCHEMA = "ctamap.annual-immutable.upload-contract.v1"
LEGACY_PROGRESS_SCHEMA = "ctamap.annual-1999.cloud_upload_progress.v1"
SUCCESSOR_PROGRESS_SCHEMA = "ctamap.annual-immutable.cloud_upload_progress.v1"
PROJECT_CONFIG_SCHEMA = "ctamap.annual-immutable.project_config_plan.v1"
IMMUTABLE_INDEX_KEY_PREFIX = "native-annual/indexes/"
IMMUTABLE_INDEX_KEY_RE = re.compile(r"^native-annual/indexes/[A-Za-z0-9_-][A-Za-z0-9._-]{0,127}\.json$")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
ENV_KEY_NAME = "ANNUAL_DOWNLOADS_INDEX_KEY"
ENV_PIN_NAME = "ANNUAL_DOWNLOADS_INDEX_SHA256"
PUT_MAX_ATTEMPTS = 3

class FileLock:
    def __init__(self, path):
        self.path = Path(path); self.fh = None
    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = self.path.open("a+b")
        if os.name == "nt":
            import msvcrt
            self.fh.seek(0, os.SEEK_END)
            if self.fh.tell() == 0:
                self.fh.write(b"0"); self.fh.flush()
            self.fh.seek(0)
            msvcrt.locking(self.fh.fileno(), msvcrt.LK_NBLCK, 1)
        return self
    def __exit__(self, *a):
        try:
            if self.fh is not None and os.name == "nt":
                import msvcrt
                self.fh.seek(0)
                try: msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError: pass
        finally:
            try: self.fh.close()
            except Exception: pass
        return False

def now_utc(): return datetime.now(timezone.utc).isoformat()

def sha_file(p):
    h = hashlib.sha256()
    with Path(p).open("rb") as f:
        for b in iter(lambda: f.read(1024 * 1024), b""): h.update(b)
    return h.hexdigest()

def sha_bytes(data): return hashlib.sha256(data).hexdigest()

def load_env():
    vals = {}
    for line in ENV_PATH.read_text(encoding="utf-8", errors="replace").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            vals[k.strip()] = "".join(ch for ch in v.strip().strip('"\'') if ch not in "\u200b\u200c\u200d\ufeff" and not ch.isspace())
    return vals

def parse_aws_cli(raw):
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("config_missing_aws_cli")
    text = raw.strip()
    if text.startswith("["):
        try:
            command = json.loads(text)
        except Exception:
            raise ValueError("config_invalid_aws_cli")
        if not isinstance(command, list) or not command or not all(
                isinstance(part, str) and part for part in command):
            raise ValueError("config_invalid_aws_cli")
    else:
        try:
            command = shlex.split(text, posix=True)
        except ValueError:
            raise ValueError("config_invalid_aws_cli")
        if not command:
            raise ValueError("config_invalid_aws_cli")
    executable = command[0]
    if os.path.sep in executable or (os.path.altsep and os.path.altsep in executable):
        if not Path(executable).is_file():
            raise ValueError("config_aws_cli_missing")
    else:
        import shutil
        resolved = shutil.which(executable)
        if not resolved:
            raise ValueError("config_aws_cli_missing")
        command[0] = resolved
    return command


def validate_endpoint_for_account(raw, account_id):
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("config_missing_endpoint")
    endpoint = raw.strip().rstrip("/")
    if not re.fullmatch(r"https://[A-Za-z0-9-]+\.r2\.cloudflarestorage\.com", endpoint):
        raise ValueError("config_invalid_endpoint")
    host = endpoint.split("://", 1)[1]
    if not isinstance(account_id, str) or not account_id.strip():
        raise ValueError("account_id_missing")
    if host.split(".", 1)[0].lower() != account_id.strip().lower():
        raise ValueError("endpoint_account_mismatch")
    return endpoint


def content_type(key):
    if key.endswith(".json"): return "application/json"
    if key.endswith(".zip"): return "application/zip"
    if key.endswith(".gpkg"): return "application/geopackage+sqlite3"
    if key.endswith(".geojson"): return "application/geo+json"
    if key.endswith(".kml"): return "application/vnd.google-earth.kml+xml"
    return "application/octet-stream"

def append_log(rec):
    rec = dict(rec); rec.setdefault("at", now_utc())
    with LOG.open("a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(rec, ensure_ascii=True, sort_keys=True, separators=(",", ":")) + "\n")
        f.flush()

def safe_rel_key(value):
    if not isinstance(value, str) or not value or value.startswith("/") or "\\" in value or ":" in value:
        return False
    if value.split("/") and any(part in ("", ".", "..") for part in value.split("/")):
        return False
    return True

def valid_meta(item, require_relative):
    if not isinstance(item, dict): return False
    key = item.get("r2_key"); size = item.get("bytes"); sha = item.get("sha256")
    if not isinstance(key, str) or not key.startswith("native-annual/") or not safe_rel_key(key[len("native-annual/"):]):
        return False
    if not isinstance(size, int) or isinstance(size, bool) or size <= 0: return False
    if not isinstance(sha, str) or not SHA_RE.fullmatch(sha): return False
    if require_relative:
        rel = item.get("relative_key")
        if not safe_rel_key(rel): return False
        if key != "native-annual/" + rel: return False
    return True

def validate_contract(contract, bucket):
    if not isinstance(contract, dict):
        raise ValueError("contract_invalid")
    schema = contract.get("schema")
    if schema == SUCCESSOR_CONTRACT_SCHEMA:
        successor = True
    elif schema == LEGACY_CONTRACT_SCHEMA:
        successor = False
    else:
        raise ValueError("contract_schema_invalid")
    contract_bucket = contract.get("bucket")
    if contract_bucket is not None:
        if not isinstance(contract_bucket, str) or contract_bucket != bucket:
            raise ValueError("contract_bucket_mismatch")
    elif successor:
        raise ValueError("contract_bucket_required")

    objects = contract.get("objects")
    idx = contract.get("index_object")
    retained = contract.get("retained_objects", [])
    if not isinstance(objects, list) or not objects: raise ValueError("contract_objects_invalid")
    if not valid_meta(idx, False): raise ValueError("contract_index_invalid")
    if new_index_key := idx.get("r2_key"):
        if successor:
            if not new_index_key.startswith(IMMUTABLE_INDEX_KEY_PREFIX) or not IMMUTABLE_INDEX_KEY_RE.fullmatch(new_index_key):
                raise ValueError("contract_index_key_not_immutable")
        elif new_index_key != "native-annual/index.json":
            raise ValueError("contract_index_key_invalid")
    if not isinstance(retained, list): raise ValueError("contract_retained_invalid")
    for item in retained:
        if not valid_meta(item, False): raise ValueError("contract_retained_invalid")

    expected = {}
    for item in objects:
        if not valid_meta(item, True): raise ValueError("contract_object_invalid")
        key = item["r2_key"]
        if key in expected: raise ValueError("contract_duplicate_key")
        expected[key] = item
    if idx["r2_key"] in expected: raise ValueError("contract_duplicate_key")
    expected[idx["r2_key"]] = idx
    for item in retained:
        key = item["r2_key"]
        if key in expected: raise ValueError("contract_duplicate_key")
        expected[key] = item

    declared_count = contract.get("expected_bucket_objects_after_upload")
    if declared_count is not None:
        if not isinstance(declared_count, int) or isinstance(declared_count, bool) or declared_count != len(expected):
            raise ValueError("contract_expected_count_mismatch")
    elif successor:
        raise ValueError("contract_expected_count_required")
    expected_bytes = sum(item["bytes"] for item in expected.values())
    declared_total = contract.get("expected_total_bytes")
    if declared_total is not None and declared_total != expected_bytes:
        raise ValueError("contract_expected_bytes_mismatch")

    project_config = None
    if successor:
        pc = contract.get("project_config")
        if not isinstance(pc, dict) or set(pc.keys()) != {"enable", "rollback"}:
            raise ValueError("project_config_invalid")
        enable = pc.get("enable"); rollback = pc.get("rollback")
        if not isinstance(enable, dict) or set(enable.keys()) != {ENV_KEY_NAME, ENV_PIN_NAME}:
            raise ValueError("project_config_invalid")
        if enable[ENV_KEY_NAME] != idx["r2_key"] or enable[ENV_PIN_NAME] != idx["sha256"]:
            raise ValueError("project_config_enable_mismatch")
        if not isinstance(rollback, dict) or set(rollback.keys()) != {ENV_KEY_NAME, ENV_PIN_NAME}:
            raise ValueError("project_config_invalid")
        r_key = rollback[ENV_KEY_NAME]; r_pin = rollback[ENV_PIN_NAME]
        if not isinstance(r_key, str) or not isinstance(r_pin, str):
            raise ValueError("project_config_rollback_invalid")
        if r_key == idx["r2_key"]:
            raise ValueError("project_config_rollback_same_key")
        retained_match = [item for item in retained if item["r2_key"] == r_key and item["sha256"] == r_pin]
        if not retained_match:
            raise ValueError("project_config_rollback_mismatch")
        project_config = {
            "enable": dict(enable),
            "rollback": dict(rollback),
            "rollback_bytes": retained_match[0]["bytes"],
        }
    return {
        "successor": successor,
        "objects": objects,
        "index": idx,
        "retained": retained,
        "expected": expected,
        "project_config": project_config,
    }

def write_json_atomic(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}.{time.time_ns()}")
    tmp.write_text(json.dumps(obj, ensure_ascii=True, indent=2), encoding="utf-8")
    try: os.replace(tmp, path)
    except PermissionError:
        try: tmp.unlink()
        except Exception: pass
        path.write_text(json.dumps(obj, ensure_ascii=True, indent=2), encoding="utf-8")

class Client:
    def __init__(self, acct, token):
        self.base = "https://api.cloudflare.com/client/v4/accounts/" + acct + "/r2/buckets/" + BUCKET
        self.token = token
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    def request(self, method, path, data=None, headers=None, timeout=900):
        if method != "GET":
            raise ValueError("read_only_rest_client")
        hd = {"Authorization": "Bearer " + self.token, "User-Agent": "CTAmap-annual-upload/1.0"}
        if headers: hd.update(headers)
        req = urllib.request.Request(self.base + path, data=data, headers=hd, method="GET")
        t0 = time.monotonic()
        try:
            with self.opener.open(req, timeout=timeout) as r:
                body = r.read(); return r.status, dict(r.headers), body, round(time.monotonic() - t0, 3)
        except urllib.error.HTTPError as e:
            body = e.read(); return e.code, dict(e.headers or {}), body, round(time.monotonic() - t0, 3)
        except Exception as e:
            return None, {}, json.dumps({"exception": type(e).__name__, "message": str(e)[:300]}).encode(), round(time.monotonic() - t0, 3)
    def list_objects(self):
        out = {}; cursor = None; pages = 0
        while True:
            q = "per_page=1000" + ("&cursor=" + urllib.parse.quote(cursor) if cursor else "")
            st, hd, body, ms = self.request("GET", "/objects?" + q, timeout=120)
            if st != 200: raise RuntimeError(f"list_http_{st}")
            j = json.loads(body.decode("utf-8")); res = j.get("result"); res = res.get("objects") if isinstance(res, dict) else res
            for x in res or []:
                if isinstance(x, dict) and isinstance(x.get("key"), str):
                    out[x["key"]] = {"key": x["key"], "size": x.get("size"), "etag": x.get("etag")}
            info = j.get("result_info") if isinstance(j.get("result_info"), dict) else {}
            cursor = info.get("cursor"); pages += 1
            if not info.get("is_truncated") or not cursor or pages > 100: break
        return out
    def get_digest(self, key):
        enc = urllib.parse.quote(key, safe="/")
        st, hd, body, ms = self.request("GET", "/objects/" + enc, timeout=900)
        return {"http": st, "ms": ms, "bytes": len(body) if st == 200 else None, "sha256": hashlib.sha256(body).hexdigest() if st == 200 else None}


class AwsCliTransport:
    """Conditional create-only immutable writer via standard AWS CLI S3 API.

    Mirrors the verified ctamap_native_publish_ops.py AWS CLI/S3 execution and
    error-classification pattern. No SigV4 code is reimplemented here; the
    explicit --aws-cli-json command supplies credentials/configuration.
    """
    def __init__(self, aws_command, bucket, endpoint, work_dir, timeout=900):
        self.aws_command = list(aws_command)
        self.bucket = bucket
        self.endpoint = endpoint
        self.work_dir = Path(work_dir)
        self.timeout = float(timeout)

    def _run(self, operation, args, timeout=None):
        command = [
            *self.aws_command, "s3api", operation, *args,
            "--bucket", self.bucket, "--endpoint-url", self.endpoint,
            "--region", "auto", "--output", "json",
        ]
        env = dict(_os_environ)
        env["AWS_PAGER"] = ""
        env["AWS_MAX_ATTEMPTS"] = "1"
        try:
            proc = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  env=env, timeout=timeout if timeout is not None else self.timeout,
                                  check=False)
            return proc.returncode, proc.stdout, proc.stderr, False
        except subprocess.TimeoutExpired:
            return None, b"", b"timeout", True

    @staticmethod
    def _classify(stderr, timed_out):
        if timed_out:
            return "timeout", None
        text = stderr.decode("utf-8", "replace")
        match = re.search(r"An error occurred \(([^)]+)\) when calling the \w+ operation", text)
        aws_code = match.group(1) if match else None
        lowered = text.lower()
        if "preconditionfailed" in lowered or aws_code in ("PreconditionFailed", "412"):
            return "precondition_failed", aws_code
        if ("conditionalrequestconflict" in lowered or "objectlockedbybucketpolicy" in lowered
                or aws_code in ("ConditionalRequestConflict", "ObjectLockedByBucketPolicy", "409")):
            return "conditional_conflict", aws_code
        if ("accessdenied" in lowered or "invalidaccesskeyid" in lowered or "signaturedoesnotmatch" in lowered
                or "nocredentials" in lowered or "expiredtoken" in lowered or "authfailure" in lowered
                or "unauthorized" in lowered or aws_code in ("403", "AccessDenied", "Forbidden")):
            return "auth_error", aws_code
        if ("nosuchkey" in lowered or "notfound" in lowered or "not found" in lowered
                or aws_code in ("404", "NoSuchKey", "NotFound")):
            return "not_found", aws_code
        if ("timed out" in lowered or "timeout" in lowered or "readtimeout" in lowered
                or "connecttimeout" in lowered or "could not connect" in lowered
                or "connection reset" in lowered or "endpointconnectionerror" in lowered):
            return "timeout", aws_code
        return "unknown", aws_code

    def put_object(self, key, data, content_type, if_none_match="*"):
        self.work_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.work_dir / f".upload-put-{os.getpid()}-{time.time_ns()}.body"
        try:
            tmp.write_bytes(data)
            args = ["--key", key, "--body", str(tmp), "--content-type", content_type]
            if if_none_match is not None:
                args += ["--if-none-match", if_none_match]
            rc, stdout, stderr, timed_out = self._run("put-object", args, timeout=self.timeout)
            if timed_out:
                return {"ok": False, "http": None, "kind": "timeout", "aws_code": None, "retryable": True}
            if rc != 0:
                kind, aws_code = self._classify(stderr, timed_out)
                status = {"precondition_failed": 412, "conditional_conflict": 409,
                          "not_found": 404, "auth_error": 403}.get(kind)
                return {"ok": False, "http": status, "kind": kind, "aws_code": aws_code,
                        "retryable": kind not in ("auth_error",)}
            meta = {}
            if stdout.strip():
                try:
                    meta = json.loads(stdout.decode("utf-8", "strict"))
                except Exception:
                    meta = {}
            return {"ok": True, "http": 200, "kind": "ok",
                    "etag": meta.get("ETag") if isinstance(meta, dict) else None,
                    "retryable": False}
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass


def put_create_only(writer, client, key, data, ctype, expected_bytes, expected_sha, kind, key_len,
                    put_start_event="put_start", readback_event="get_readback"):
    """Conditional create-only PUT (S3 AWS CLI) + reconciliation.

    Returns {"ok": True, "action": "uploaded"|"reused", "put_status": ..., "attempt": ...,
             "reason": ..., "put_ms": ..., "readback": {...}}
    or {"ok": False, "error": ..., "put_status": ..., "attempt": ..., "reason": ..., ...}.

    Rules:
    - The write transport MUST execute S3 PutObject with --if-none-match *.
    - Success: full GET byte/SHA readback must match before success.
    - 412/409, timeout/http=None, 5xx, or any other non-2xx: do a full GET
      size/SHA first. Same content -> reuse (never overwrite). Different
      content -> reject no overwrite. Only a confirmed GET 404 (object absent)
      is eligible for bounded conditional retry.
    """
    for attempt in range(1, PUT_MAX_ATTEMPTS + 1):
        append_log({"event": put_start_event, "kind": kind, "key_len": key_len,
                    "bytes": expected_bytes, "sha256": expected_sha,
                    "attempt": attempt, "conditional": "If-None-Match:*"})
        res = writer.put_object(key, data, ctype)
        http = res.get("http")
        ms = res.get("ms")
        append_log({"event": "put_result", "kind": kind, "key_len": key_len,
                    "attempt": attempt, "http": http, "ms": ms, "etag": res.get("etag"),
                    "transport_kind": res.get("kind"), "aws_code": res.get("aws_code")})
        if res.get("kind") == "auth_error" or (res.get("retryable") is False and not res.get("ok")):
            return {"ok": False, "error": "put_transport_" + str(res.get("kind") or "failed"),
                    "put_status": http, "attempt": attempt,
                    "reason": "transport_" + str(res.get("kind") or "failed") + "_" + str(res.get("aws_code"))}
        if res.get("ok") or (isinstance(http, int) and 200 <= http < 300):
            d = client.get_digest(key)
            match = d.get("http") == 200 and d.get("bytes") == expected_bytes and d.get("sha256") == expected_sha
            append_log({"event": readback_event, "kind": kind, "key_len": key_len,
                        "attempt": attempt, "http": d.get("http"), "ms": d.get("ms"),
                        "bytes": d.get("bytes"), "sha256": d.get("sha256"), "match": match,
                        "reason": "created"})
            if match:
                return {"ok": True, "action": "uploaded", "put_status": http or 200, "attempt": attempt,
                        "reason": "created", "put_ms": ms, "readback": d}
            return {"ok": False, "error": "readback_mismatch", "put_status": http or 200, "attempt": attempt,
                    "reason": "created_readback_mismatch", "readback": d}
        # Non-2xx or unknown transport result: reconcile with full GET first.
        d = client.get_digest(key)
        d_http = d.get("http")
        if d_http == 200:
            if d.get("bytes") == expected_bytes and d.get("sha256") == expected_sha:
                reason = f"put_http_{http}_existing_same" if http is not None else "put_unknown_existing_same"
                append_log({"event": "put_reconciled_reused", "kind": kind, "key_len": key_len,
                            "attempt": attempt, "put_http": http, "reason": reason,
                            "bytes": d.get("bytes"), "sha256": d.get("sha256")})
                return {"ok": True, "action": "reused", "put_status": http, "attempt": attempt,
                        "reason": reason, "put_ms": ms, "readback": d}
            reason = f"put_http_{http}_existing_conflict" if http is not None else "put_unknown_existing_conflict"
            append_log({"event": "put_reconcile_conflict", "kind": kind, "key_len": key_len,
                        "attempt": attempt, "put_http": http, "reason": reason,
                        "observed_bytes": d.get("bytes"), "observed_sha256": d.get("sha256")})
            return {"ok": False,
                    "error": "existing_sha_conflict" if d.get("bytes") == expected_bytes else "existing_size_conflict",
                    "put_status": http, "attempt": attempt, "reason": reason, "readback": d}
        if d_http == 404:
            # Confirmed absent (including PUT 404 / unknown result); only this
            # path may retry, and the retry still carries If-None-Match: *.
            if attempt < PUT_MAX_ATTEMPTS:
                reason = f"put_http_{http}_confirmed_absent" if http is not None else "put_unknown_confirmed_absent"
                append_log({"event": "put_retry_safe_absent", "kind": kind, "key_len": key_len,
                            "attempt": attempt, "put_http": http, "reason": reason})
                continue
            return {"ok": False,
                    "error": "put_retries_exhausted" if http != 404 else "put_not_found_retries_exhausted",
                    "put_status": http, "attempt": attempt, "reason": "confirmed_absent_retries_exhausted"}
        # Reconcile GET itself failed: outcome still unknown; fail closed, no blind retry.
        return {"ok": False, "error": "put_outcome_unknown", "put_status": http, "attempt": attempt,
                "reason": f"reconcile_get_http_{d_http}"}
    return {"ok": False, "error": "put_retries_exhausted", "put_status": None,
            "attempt": PUT_MAX_ATTEMPTS, "reason": "attempts_exhausted"}

def write_progress(prog):
    write_json_atomic(PROGRESS, prog)

def verify_progress(prog, model):
    if not isinstance(prog, dict):
        raise ValueError("progress_invalid")
    allowed = {LEGACY_PROGRESS_SCHEMA, SUCCESSOR_PROGRESS_SCHEMA}
    if prog.get("schema") not in allowed:
        raise ValueError("progress_schema_invalid")
    if prog.get("bucket") != BUCKET:
        raise ValueError("progress_bucket_mismatch")
    if prog.get("contract_sha256") != CONTRACT_SHA:
        raise ValueError("progress_contract_mismatch")
    if not isinstance(prog.get("objects"), dict):
        raise ValueError("progress_objects_invalid")
    return prog

def main():
    global CONTRACT, CONTRACT_SHA, ACCEPT, ACCEPT_SHA, SOURCE_ROOT, BUCKET, PROGRESS, LOG, LOCK, ENV_PATH, ENDPOINT_URL, AWS_CLI_JSON
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0, help="max missing data objects to upload this run; 0=all")
    ap.add_argument("--contract", required=True, help="explicit contract path (legacy or successor schema)")
    ap.add_argument("--contract-sha256", required=True, help="exact SHA-256 for --contract")
    ap.add_argument("--acceptance", required=True, help="explicit authorization receipt path")
    ap.add_argument("--acceptance-sha256", required=True, help="exact SHA-256 for --acceptance")
    ap.add_argument("--source-root", required=True, help="explicit local source root")
    ap.add_argument("--progress", required=True, help="explicit local progress file path")
    ap.add_argument("--log", required=True, help="explicit local append-only log path")
    ap.add_argument("--lock", required=True, help="explicit local single-writer lock path")
    ap.add_argument("--env-file", required=True, help="explicit protected env file path")
    ap.add_argument("--bucket", required=True, help="explicit target R2 bucket name")
    ap.add_argument("--endpoint-url", required=True, help="explicit R2 S3-compatible endpoint URL; must match account in --env-file")
    ap.add_argument("--aws-cli-json", required=True, help="explicit AWS CLI command as JSON list or shell string; uses protected credential configuration")
    ap.add_argument("--project-config-out", default=None, help="optional local project key/pin plan output path")
    args = ap.parse_args()
    CONTRACT = Path(args.contract)
    CONTRACT_SHA = args.contract_sha256
    ACCEPT = Path(args.acceptance)
    ACCEPT_SHA = args.acceptance_sha256
    SOURCE_ROOT = Path(args.source_root)
    PROGRESS = Path(args.progress)
    LOG = Path(args.log)
    LOCK = Path(args.lock)
    ENV_PATH = Path(args.env_file)
    BUCKET = args.bucket
    ENDPOINT_URL = args.endpoint_url
    AWS_CLI_JSON = args.aws_cli_json
    if not CONTRACT.is_file():
        print(json.dumps({"ok": False, "error": "contract_missing"})); return 2
    if sha_file(CONTRACT) != CONTRACT_SHA:
        print(json.dumps({"ok": False, "error": "contract_sha_mismatch"})); return 2
    if not ACCEPT.is_file():
        print(json.dumps({"ok": False, "error": "acceptance_missing"})); return 2
    if sha_file(ACCEPT) != ACCEPT_SHA:
        print(json.dumps({"ok": False, "error": "acceptance_sha_mismatch"})); return 2
    contract = json.loads(CONTRACT.read_text(encoding="utf-8"))
    try:
        model = validate_contract(contract, BUCKET)
    except ValueError as e:
        print(json.dumps({"ok": False, "error": str(e)})); return 2
    vals = load_env(); acct = vals.get("CLOUDFLARE_ACCOUNT_ID", ""); token = vals.get("CLOUDFLARE_API_TOKEN", "")
    if not acct or not token:
        print(json.dumps({"ok": False, "error": "missing_env"})); return 2
    try:
        endpoint = validate_endpoint_for_account(ENDPOINT_URL, acct)
        aws_command = parse_aws_cli(AWS_CLI_JSON)
    except ValueError as e:
        print(json.dumps({"ok": False, "error": str(e)})); return 2
    client = Client(acct, token)
    writer = AwsCliTransport(aws_command, BUCKET, endpoint, PROGRESS.parent)
    try:
        lock = FileLock(LOCK); lock.__enter__()
    except Exception as e:
        print(json.dumps({"ok": False, "error": "annual_writer_lock_held", "detail": str(e)[:160]})); return 3
    try:
        progress_schema = SUCCESSOR_PROGRESS_SCHEMA if model["successor"] else LEGACY_PROGRESS_SCHEMA
        if PROGRESS.is_file():
            try:
                prog = verify_progress(json.loads(PROGRESS.read_text(encoding="utf-8")), model)
            except ValueError as e:
                append_log({"event": "progress_rejected", "error": str(e)})
                print(json.dumps({"ok": False, "error": str(e)})); return 2
        else:
            prog = {"schema": progress_schema, "bucket": BUCKET, "contract_sha256": CONTRACT_SHA, "objects": {}, "started_utc": now_utc(), "complete": False}
        append_log({"event": "upload_start", "pid": os.getpid(), "limit": args.limit, "bucket": BUCKET})
        remote = client.list_objects()
        expected = model["expected"]
        allowed = set(expected.keys())
        unexpected = sorted(k for k in remote if k not in allowed)
        if unexpected:
            append_log({"event": "unexpected_remote", "count": len(unexpected)})
            print(json.dumps({"ok": False, "error": "unexpected_remote_objects", "count": len(unexpected)})); return 3
        # Verify every existing remote object by real GET byte/SHA readback
        # before any write. Same-key/same-SHA objects are reused, never PUT.
        reused_existing = 0
        for k in sorted(remote):
            meta = remote[k]
            exp = expected[k]
            if meta.get("size") != exp["bytes"]:
                append_log({"event": "existing_size_conflict", "key_len": len(k), "expected_bytes": exp["bytes"], "actual_bytes": meta.get("size")})
                print(json.dumps({"ok": False, "error": "existing_size_conflict"})); return 3
            d = client.get_digest(k)
            if d["http"] != 200 or d["sha256"] != exp["sha256"] or d["bytes"] != exp["bytes"]:
                append_log({"event": "existing_sha_conflict", "key_len": len(k), "http": d.get("http")})
                print(json.dumps({"ok": False, "error": "existing_sha_conflict"})); return 3
            prog["objects"][k] = {"kind": exp.get("kind", "index"), "bytes": exp["bytes"], "sha256": exp["sha256"], "status": "existing_verified", "readback_matches": True, "reused": True, "readback_http": d["http"], "readback_sha256": d["sha256"], "readback_bytes": d["bytes"], "updated_utc": now_utc()}
            reused_existing += 1
            append_log({"event": "existing_readback_reused", "kind": exp.get("kind", "index"), "key_len": len(k), "bytes": exp["bytes"], "sha256": exp["sha256"], "http": d["http"]})
        retained_missing = sorted(r["r2_key"] for r in model["retained"] if r["r2_key"] not in remote)
        if retained_missing:
            append_log({"event": "retained_missing", "count": len(retained_missing)})
            print(json.dumps({"ok": False, "error": "retained_missing", "count": len(retained_missing)})); return 3
        data_remote_initial = remote
        write_progress(prog)
        # Data objects first (new missing objects only; existing ones stay reused).
        uploaded = 0
        pending_before = [o for o in model["objects"] if o["r2_key"] not in data_remote_initial]
        for obj in sorted(model["objects"], key=lambda o: o["bytes"]):
            key = obj["r2_key"]
            if key in data_remote_initial:
                continue
            local = SOURCE_ROOT / obj["relative_key"]
            if not local.is_file():
                append_log({"event": "local_missing", "kind": obj.get("kind"), "key_len": len(key)})
                print(json.dumps({"ok": False, "error": "local_missing", "kind": obj.get("kind")})); return 3
            st = local.stat()
            if st.st_size != obj["bytes"]:
                append_log({"event": "local_size_mismatch", "kind": obj.get("kind"), "key_len": len(key)})
                print(json.dumps({"ok": False, "error": "local_size_mismatch"})); return 3
            data = local.read_bytes()
            if len(data) != obj["bytes"] or sha_bytes(data) != obj["sha256"]:
                append_log({"event": "local_sha_mismatch", "kind": obj.get("kind"), "key_len": len(key)})
                print(json.dumps({"ok": False, "error": "local_sha_mismatch"})); return 3
            put_out = put_create_only(
                writer, client, key, data, content_type(key), obj["bytes"], obj["sha256"],
                obj.get("kind", "object"), len(key),
            )
            d = put_out.get("readback") or {}
            if not put_out.get("ok"):
                status = "conflict" if str(put_out.get("error", "")).endswith("_conflict") or put_out.get("error") == "readback_mismatch" else "put_failed"
                prog["objects"][key] = {
                    "kind": obj.get("kind"), "bytes": obj["bytes"], "sha256": obj["sha256"],
                    "status": status, "error": put_out.get("error"),
                    "put_http": put_out.get("put_status"), "put_attempt": put_out.get("attempt"),
                    "reason": put_out.get("reason"), "updated_utc": now_utc(),
                }
                write_progress(prog)
                print(json.dumps({
                    "ok": False, "error": put_out.get("error"), "kind": obj.get("kind"),
                    "http": put_out.get("put_status"), "attempt": put_out.get("attempt"),
                    "reason": put_out.get("reason"),
                }, ensure_ascii=True)); return 3
            if put_out["action"] == "uploaded":
                prog["objects"][key] = {
                    "kind": obj.get("kind"), "bytes": obj["bytes"], "sha256": obj["sha256"],
                    "status": "uploaded_verified", "readback_matches": True,
                    "put_http": put_out.get("put_status"), "put_attempt": put_out.get("attempt"),
                    "put_reason": put_out.get("reason"), "put_ms": put_out.get("put_ms"),
                    "readback_http": d.get("http"), "readback_ms": d.get("ms"),
                    "readback_bytes": d.get("bytes"), "readback_sha256": d.get("sha256"),
                    "updated_utc": now_utc(),
                }
                uploaded += 1
            else:
                prog["objects"][key] = {
                    "kind": obj.get("kind"), "bytes": obj["bytes"], "sha256": obj["sha256"],
                    "status": "existing_verified", "readback_matches": True, "reused": True,
                    "put_http": put_out.get("put_status"), "put_attempt": put_out.get("attempt"),
                    "put_reason": put_out.get("reason"), "put_ms": put_out.get("put_ms"),
                    "readback_http": d.get("http"), "readback_ms": d.get("ms"),
                    "readback_bytes": d.get("bytes"), "readback_sha256": d.get("sha256"),
                    "updated_utc": now_utc(),
                }
            write_progress(prog)
            if args.limit and uploaded >= args.limit:
                append_log({"event": "limit_reached", "uploaded_this_run": uploaded, "limit": args.limit})
                print(json.dumps({"ok": True, "mode": "limit_reached", "uploaded_this_run": uploaded, "remaining_data": max(0, len(pending_before) - uploaded)}, ensure_ascii=True)); return 0
        # All data objects must be verified before index.
        data_remote = client.list_objects()
        unexpected2 = sorted(k for k in data_remote if k not in allowed)
        if unexpected2:
            append_log({"event": "unexpected_remote_before_index", "count": len(unexpected2)})
            print(json.dumps({"ok": False, "error": "unexpected_remote_objects", "count": len(unexpected2)})); return 3
        unverified = []
        for o in model["objects"]:
            rec = prog["objects"].get(o["r2_key"]) or {}
            if rec.get("readback_matches") is not True or o["r2_key"] not in data_remote \
                    or data_remote[o["r2_key"]].get("size") != o["bytes"]:
                unverified.append(o["r2_key"])
        for r in model["retained"]:
            if r["r2_key"] not in data_remote or data_remote[r["r2_key"]].get("size") != r["bytes"]:
                unverified.append(r["r2_key"])
        if unverified:
            append_log({"event": "data_incomplete_before_index", "missing": len(unverified)})
            print(json.dumps({"ok": False, "error": "data_incomplete_before_index", "missing": len(unverified)})); return 3
        # Index key LAST. Existing same-key/same-SHA index is GET-readback reused.
        idx = model["index"]; key = idx["r2_key"]
        if key in data_remote:
            d = client.get_digest(key)
            match = d["http"] == 200 and d["bytes"] == idx["bytes"] and d["sha256"] == idx["sha256"]
            append_log({"event": "index_existing_readback", "http": d["http"], "bytes": d["bytes"], "sha256": d["sha256"], "match": match})
            if not match:
                print(json.dumps({"ok": False, "error": "index_readback_mismatch"})); return 3
            prog["objects"][key] = {"kind": "index", "bytes": idx["bytes"], "sha256": idx["sha256"], "status": "existing_verified", "readback_matches": True, "reused": True, "readback_http": d["http"], "readback_ms": d["ms"], "readback_bytes": d["bytes"], "readback_sha256": d["sha256"], "updated_utc": now_utc()}
            index_action = "reused"
        else:
            idx_path = SOURCE_ROOT / "index.json"; data = idx_path.read_bytes()
            if len(data) != idx["bytes"] or sha_bytes(data) != idx["sha256"]:
                append_log({"event": "index_local_mismatch"})
                print(json.dumps({"ok": False, "error": "index_local_mismatch"})); return 3
            put_out = put_create_only(
                writer, client, key, data, "application/json", idx["bytes"], idx["sha256"],
                "index", len(key), put_start_event="index_put_start", readback_event="index_get_readback",
            )
            d = put_out.get("readback") or {}
            if not put_out.get("ok"):
                index_error = put_out.get("error")
                if index_error == "readback_mismatch":
                    index_error = "index_readback_mismatch"
                prog["objects"][key] = {
                    "kind": "index", "bytes": idx["bytes"], "sha256": idx["sha256"],
                    "status": "conflict" if str(index_error or "").endswith("_conflict") else "index_put_failed",
                    "error": index_error, "put_http": put_out.get("put_status"),
                    "put_attempt": put_out.get("attempt"), "reason": put_out.get("reason"),
                    "updated_utc": now_utc(),
                }
                write_progress(prog)
                print(json.dumps({
                    "ok": False, "error": index_error or "index_put_failed",
                    "http": put_out.get("put_status"), "attempt": put_out.get("attempt"),
                    "reason": put_out.get("reason"),
                }, ensure_ascii=True)); return 3
            index_action = put_out["action"]
            prog["objects"][key] = {
                "kind": "index", "bytes": idx["bytes"], "sha256": idx["sha256"],
                "status": "uploaded_verified" if index_action == "uploaded" else "existing_verified",
                "readback_matches": True, "reused": index_action == "reused",
                "put_http": put_out.get("put_status"), "put_attempt": put_out.get("attempt"),
                "put_reason": put_out.get("reason"), "put_ms": put_out.get("put_ms"),
                "readback_http": d.get("http"), "readback_ms": d.get("ms"),
                "readback_bytes": d.get("bytes"), "readback_sha256": d.get("sha256"),
                "updated_utc": now_utc(),
            }
            write_progress(prog)
        write_progress(prog)
        final = client.list_objects()
        expected_keys = set(expected.keys())
        extra = sorted(k for k in final if k not in expected_keys); missing = sorted(k for k in expected_keys if k not in final)
        bad_size = sorted(k for k in expected_keys if k in final and final[k].get("size") != expected[k]["bytes"])
        total_bytes = sum(v.get("size") or 0 for v in final.values())
        expected_bytes = sum(item["bytes"] for item in expected.values())
        expected_objects = len(expected)
        ok = not extra and not missing and not bad_size and len(final) == expected_objects and total_bytes == expected_bytes
        reused_data = sum(1 for o in model["objects"] if o["r2_key"] in data_remote_initial)
        prog["complete"] = ok; prog["completed_utc"] = now_utc(); prog["final"] = {"objects": len(final), "bytes": total_bytes, "expected_objects": expected_objects, "expected_bytes": expected_bytes, "extra": len(extra), "missing": len(missing), "bad_size": len(bad_size), "reused_existing": reused_existing, "reused_data": reused_data, "index_action": index_action}
        project_config_out = None
        if ok and model["project_config"] is not None:
            pc = model["project_config"]
            idx_rec = prog["objects"].get(idx["r2_key"]) or {}
            rb_key = pc["rollback"][ENV_KEY_NAME]; rb_pin = pc["rollback"][ENV_PIN_NAME]
            rb_rec = prog["objects"].get(rb_key) or {}
            strict_ok = (
                idx_rec.get("readback_matches") is True
                and idx_rec.get("readback_sha256") == idx["sha256"]
                and idx_rec.get("readback_bytes") == idx["bytes"]
                and pc["enable"][ENV_KEY_NAME] == idx["r2_key"]
                and pc["enable"][ENV_PIN_NAME] == idx["sha256"]
                and rb_rec.get("readback_matches") is True
                and rb_rec.get("readback_sha256") == rb_pin
                and rb_rec.get("readback_bytes") == pc["rollback_bytes"]
                and rb_key in final
                and final[rb_key].get("size") == pc["rollback_bytes"]
            )
            if not strict_ok:
                prog["complete"] = False
                write_progress(prog)
                append_log({"event": "project_config_rollback_mismatch"})
                print(json.dumps({"ok": False, "error": "project_config_rollback_mismatch"})); return 3
            project_config_out = {
                "schema": PROJECT_CONFIG_SCHEMA,
                "created_utc": now_utc(),
                "bucket": BUCKET,
                "contract_sha256": CONTRACT_SHA,
                "enable": pc["enable"],
                "rollback": pc["rollback"],
                "index": {"key": idx["r2_key"], "bytes": idx["bytes"], "sha256": idx["sha256"],
                          "readback_sha256": idx_rec.get("readback_sha256"), "index_action": index_action},
                "rollback_index": {"key": rb_key, "bytes": pc["rollback_bytes"], "sha256": rb_pin,
                                   "readback_sha256": rb_rec.get("readback_sha256"), "reused": bool(rb_rec.get("reused"))},
            }
            prog["project_config"] = project_config_out
            if args.project_config_out:
                write_json_atomic(args.project_config_out, project_config_out)
        write_progress(prog)
        append_log({"event": "upload_complete" if ok else "upload_final_mismatch", "objects": len(final), "bytes": total_bytes, "ok": ok})
        out = {"ok": ok, "bucket": BUCKET, "uploaded_this_run": uploaded, "reused_existing": reused_existing, "reused_data": reused_data, "index_action": index_action, "final_objects": len(final), "final_bytes": total_bytes, "expected_objects": expected_objects, "expected_bytes": expected_bytes, "extra": len(extra), "missing": len(missing), "bad_size": len(bad_size)}
        if project_config_out is not None:
            out["project_config"] = project_config_out
        print(json.dumps(out, ensure_ascii=True)); return 0 if ok else 3
    finally:
        lock.__exit__(None, None, None)

if __name__ == "__main__":
    raise SystemExit(main())
