#!/usr/bin/env python3
"""Read-only preflight for CTAmap web-next.

Default mode reads runtime/cloudflare.env or environment variables for only
CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN.  All requests are GETs to
https://api.cloudflare.com; redirects are refused.  Output reports only
present/missing flags and never prints credentials or full IDs.

Optional --mail-owner-* mode is a fully offline mail/Owner acceptance check
over explicit local input paths; it never performs network requests and emits
only masked presence/status flags.  --mail-owner-self-test uses synthetic data
only and requires no files outside a temporary directory.
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import ssl
import sys
import tempfile
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ENV_FILE = ROOT / "runtime" / "cloudflare.env"
API_PREFIX = "https://api.cloudflare.com/client/v4"
ACCOUNT_SUFFIX = "40c9"
PROJECT = "shengshixian"
CUSTOM_DOMAIN = "www.shengshixian.com"
CREDENTIAL_KEYS = ("CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_API_TOKEN")
MAIL_OWNER_CONFIG_KEYS = (
    "OWNER_ADMIN_GITHUB_ID", "OWNER_ADMIN_PASSWORD", "OWNER_NOTIFY_EMAIL",
    "TENCENT_SES_OWNER_NOTICE_TEMPLATE_ID", "TENCENT_SES_ALLOWED_RECIPIENTS",
    "AUTH_EMAIL_PROVIDER", "AUTH_EMAIL_FROM", "TENCENT_SES_OTP_TEMPLATE_ID",
    "TENCENT_SES_REGION", "TENCENT_SES_SECRET_ID", "TENCENT_SES_SECRET_KEY",
)
MAIL_OWNER_ALL_KEYS = (
    "OWNER_ADMIN_GITHUB_ID", "OWNER_ADMIN_PASSWORD",
    "OWNER_NOTIFY_EMAIL", "TENCENT_SES_OWNER_NOTICE_TEMPLATE_ID",
)
MAIL_OWNER_NOTIFY_KEYS = ("OWNER_NOTIFY_EMAIL", "TENCENT_SES_OWNER_NOTICE_TEMPLATE_ID")
MAIL_OWNER_EVENT_TYPES = (
    "otp_registration", "otp_relogin", "public_message_created", "private_clue_created",
)
MAIL_OWNER_EVENT_CHANNELS = {
    "otp_registration": "otp_mailbox",
    "otp_relogin": "otp_mailbox",
    "public_message_created": "owner_notify_mailbox",
    "private_clue_created": "owner_notify_mailbox",
}
# Recognized observation source IDs and the channels each may attest.
# Arbitrary source strings or self-reported trusted=true are rejected.
MAIL_OWNER_TRUSTED_SOURCE_CHANNELS = {
    "authorized_mailbox_receipt": {"otp_mailbox", "owner_notify_mailbox"},
    "provider_inbox_receipt": {"otp_mailbox", "owner_notify_mailbox"},
    "human_receiver": {"otp_mailbox", "owner_notify_mailbox"},
    "controlled_mailbox_probe": {"otp_mailbox", "owner_notify_mailbox"},
}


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


def read_mail_owner_config_presence(path) -> dict:
    fields = {k: "unknown" for k in MAIL_OWNER_CONFIG_KEYS}
    if not path:
        return {"source_status": "not_provided", "fields": fields, "values_emitted": False}
    p = Path(path)
    if not p.is_file():
        return {"source_status": "missing_file", "fields": fields, "values_emitted": False}
    try:
        text = p.read_text(encoding="utf-8-sig", errors="strict")
    except Exception:
        return {"source_status": "unreadable", "fields": fields, "values_emitted": False}
    seen_assignment = False
    out_fields = {k: "absent" for k in MAIL_OWNER_CONFIG_KEYS}
    for raw in text.splitlines():
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("export "):
            s = s[7:].strip()
        if "=" not in s:
            return {"source_status": "format_error", "fields": fields, "values_emitted": False}
        seen_assignment = True
        k, _, v = s.partition("=")
        k = k.strip().strip("\"'")
        if k not in out_fields:
            continue
        v = v.strip().strip("\"'")
        out_fields[k] = "present_non_empty" if v.strip() else "present_empty"
    if not seen_assignment:
        return {"source_status": "format_error", "fields": fields, "values_emitted": False}
    return {"source_status": "ok", "fields": out_fields, "values_emitted": False}


def load_mail_owner_json(path) -> tuple[dict, str]:
    if not path:
        return {}, "not_provided"
    p = Path(path)
    if not p.is_file():
        return {}, "missing_file"
    try:
        raw = p.read_text(encoding="utf-8")
    except Exception:
        return {}, "unreadable"
    try:
        d = json.loads(raw)
    except Exception:
        return {}, "invalid_json"
    if not isinstance(d, dict):
        return {}, "invalid_format"
    return d, "ok"


def evaluate_mail_owner_acceptance(probe: dict, probe_source: str, config: dict,
                                   evidence: dict, evidence_source: str) -> dict:
    fields = config.get("fields") or {k: "unknown" for k in MAIL_OWNER_CONFIG_KEYS}
    present = {k: fields.get(k) == "present_non_empty" for k in MAIL_OWNER_CONFIG_KEYS}
    config_ok = config.get("source_status") == "ok"

    providers = probe.get("providers") if isinstance(probe.get("providers"), dict) else {}
    explicit_user_null = probe.get("user", "__missing__") is None
    anon_visible = bool(
        probe_source == "ok" and probe.get("status") == 200
        and probe.get("set_cookie_present") is False
        and explicit_user_null
        and providers.get("email") is True and providers.get("github") is True
    )
    account_available = bool(anon_visible)

    owner_admin_fields_ready = bool(
        config_ok and all(present.get(k) for k in MAIL_OWNER_ALL_KEYS[:2])
    )
    owner_notify_fields_ready = bool(
        config_ok and all(present.get(k) for k in MAIL_OWNER_NOTIFY_KEYS)
    )
    owner_fields_ready = bool(config_ok and all(present.get(k) for k in MAIL_OWNER_ALL_KEYS))

    ev = evidence if evidence_source == "ok" else {}
    channels = ev.get("channels") if isinstance(ev.get("channels"), dict) else {}
    otp_observable = bool(channels.get("otp_observable") is True)
    owner_notify_observable = bool(channels.get("owner_notify_observable") is True)
    notification_available = bool(owner_fields_ready and owner_notify_observable)

    synthetic = ev.get("synthetic") if isinstance(ev.get("synthetic"), dict) else {}
    real = ev.get("real") if isinstance(ev.get("real"), dict) else {}
    synthetic_present = bool(synthetic.get("sends") or synthetic.get("inbox_confirmations"))
    real_sends = real.get("sends") if isinstance(real.get("sends"), list) else []
    real_conf = real.get("inbox_confirmations") if isinstance(real.get("inbox_confirmations"), list) else []

    def is_synthetic_marked(item: dict) -> bool:
        return bool(item.get("is_synthetic") is True or item.get("synthetic") is True)

    def valid_send(item: dict, event_type: str) -> bool:
        return bool(
            isinstance(item, dict) and not is_synthetic_marked(item)
            and item.get("event_type") == event_type
            and isinstance(item.get("send_id"), str) and item.get("send_id")
            and item.get("accepted") is True and item.get("message_id_present") is True
        )

    def valid_confirmation(item: dict, send_id: str, event_type: str) -> bool:
        if not isinstance(item, dict) or is_synthetic_marked(item):
            return False
        source = item.get("source")
        allowed_channels = MAIL_OWNER_TRUSTED_SOURCE_CHANNELS.get(source)
        if not allowed_channels:
            return False
        expected_channel = MAIL_OWNER_EVENT_CHANNELS.get(event_type)
        if item.get("channel") != expected_channel or expected_channel not in allowed_channels:
            return False
        source_id = item.get("source_id")
        if not (isinstance(source_id, str) and source_id.strip()):
            return False
        return bool(
            item.get("send_id") == send_id and item.get("event_type") == event_type
            and item.get("received") is True
        )

    events = {}
    for event_type in MAIL_OWNER_EVENT_TYPES:
        sends = [s for s in real_sends if valid_send(s, event_type)]
        accepted = bool(sends)
        verified = False
        for s in sends:
            sid = s.get("send_id")
            if any(valid_confirmation(c, sid, event_type) for c in real_conf):
                verified = True
                break
        events[event_type] = {"ses_accepted": accepted, "inbox_verified": verified}

    return {
        "source_status": {
            "config": config.get("source_status"),
            "public_probe": probe_source,
            "evidence": evidence_source,
        },
        "config_field_status": fields,
        "config_fields_present": present,
        "anonymous_provider_visible": anon_visible,
        "anonymous_probe_explicit_user_null": explicit_user_null if probe_source == "ok" else None,
        "account_available": account_available,
        "owner_fields_ready": owner_fields_ready,
        "owner_admin_fields_ready": owner_admin_fields_ready,
        "owner_notify_fields_ready": owner_notify_fields_ready,
        "notification_available": notification_available,
        "mailbox_observable": {"otp": otp_observable, "owner_notify": owner_notify_observable},
        "synthetic_receipts_present": synthetic_present,
        "real_receipts_present": bool(real_sends or real_conf),
        "synthetic_does_not_count_as_real_verified": True,
        "synthetic_marked_items_in_real_rejected": bool(
            any(is_synthetic_marked(x) for x in real_sends + real_conf if isinstance(x, dict))
        ),
        "self_reported_trusted_flag_ignored": True,
        "event_verification": events,
        "otp_registration_verified": events["otp_registration"]["inbox_verified"],
        "otp_relogin_verified": events["otp_relogin"]["inbox_verified"],
        "public_message_notification_verified": events["public_message_created"]["inbox_verified"],
        "private_clue_notification_verified": events["private_clue_created"]["inbox_verified"],
        "values_emitted": False,
    }


def mail_owner_self_test() -> int:
    cfg_ok = {
        "source_status": "ok",
        "fields": {k: "present_non_empty" for k in MAIL_OWNER_CONFIG_KEYS},
        "values_emitted": False,
    }
    probe_ok = {
        "status": 200, "user": None,
        "providers": {"email": True, "github": True},
        "set_cookie_present": False,
    }
    sends = [
        {"send_id": f"s-{e}", "event_type": e, "accepted": True, "message_id_present": True}
        for e in MAIL_OWNER_EVENT_TYPES
    ]
    confs = [
        {
            "send_id": f"s-{e}", "event_type": e, "received": True,
            "source": "authorized_mailbox_receipt", "source_id": f"receipt-{e}",
            "channel": MAIL_OWNER_EVENT_CHANNELS[e],
        }
        for e in MAIL_OWNER_EVENT_TYPES
    ]
    ev_ok = {
        "channels": {"otp_observable": True, "owner_notify_observable": True},
        "synthetic": {},
        "real": {"sends": sends, "inbox_confirmations": confs},
    }

    pos = evaluate_mail_owner_acceptance(probe_ok, "ok", cfg_ok, ev_ok, "ok")
    assert pos["anonymous_provider_visible"] is True and pos["account_available"] is True
    assert pos["owner_fields_ready"] is True and pos["notification_available"] is True
    assert pos["mailbox_observable"] == {"otp": True, "owner_notify": True}
    assert pos["otp_registration_verified"] is True and pos["otp_relogin_verified"] is True
    assert pos["public_message_notification_verified"] is True and pos["private_clue_notification_verified"] is True
    assert all(v["ses_accepted"] is True and v["inbox_verified"] is True for v in pos["event_verification"].values())
    assert pos["values_emitted"] is False

    # Anonymous probe negatives: wrong user or missing explicit user:null.
    neg_probe = evaluate_mail_owner_acceptance({**probe_ok, "user": {"id": "x"}}, "ok", cfg_ok, ev_ok, "ok")
    assert neg_probe["anonymous_provider_visible"] is False and neg_probe["account_available"] is False
    neg_probe2 = evaluate_mail_owner_acceptance(
        {"status": 200, "providers": {"email": True, "github": True}, "set_cookie_present": False},
        "ok", cfg_ok, ev_ok, "ok",
    )
    assert neg_probe2["anonymous_provider_visible"] is False

    # Confirmation alone without matching accepted send/event must not verify inbox.
    ev_conf_only = {
        "channels": ev_ok["channels"], "synthetic": {},
        "real": {"sends": [], "inbox_confirmations": [confs[0]]},
    }
    neg_inbox = evaluate_mail_owner_acceptance(probe_ok, "ok", cfg_ok, ev_conf_only, "ok")
    assert neg_inbox["otp_registration_verified"] is False and neg_inbox["event_verification"]["otp_registration"]["ses_accepted"] is False

    # Mismatched send_id or event_type must not verify inbox.
    ev_mismatch = {
        "channels": ev_ok["channels"], "synthetic": {},
        "real": {
            "sends": [sends[0]],
            "inbox_confirmations": [
                {**confs[0], "send_id": "s-b"},
                {**confs[1], "event_type": "otp_registration"},
            ],
        },
    }
    neg_mismatch = evaluate_mail_owner_acceptance(probe_ok, "ok", cfg_ok, ev_mismatch, "ok")
    assert neg_mismatch["otp_registration_verified"] is False and neg_mismatch["otp_relogin_verified"] is False
    assert neg_mismatch["event_verification"]["otp_registration"]["ses_accepted"] is True

    # dc46 red case 1: arbitrary source + self-reported trusted=true must NOT count as inbox.
    ev_self_trusted = {
        "channels": ev_ok["channels"], "synthetic": {},
        "real": {
            "sends": [sends[0]],
            "inbox_confirmations": [
                {**confs[0], "source": "arbitrary_self_report", "trusted": True},
            ],
        },
    }
    neg_self = evaluate_mail_owner_acceptance(probe_ok, "ok", cfg_ok, ev_self_trusted, "ok")
    assert neg_self["otp_registration_verified"] is False
    assert neg_self["event_verification"]["otp_registration"]["ses_accepted"] is True

    # Recognized source still needs real source_id and correct channel.
    ev_missing_id = {
        "channels": ev_ok["channels"], "synthetic": {},
        "real": {"sends": [sends[0]], "inbox_confirmations": [{**confs[0], "source_id": ""}]},
    }
    assert evaluate_mail_owner_acceptance(probe_ok, "ok", cfg_ok, ev_missing_id, "ok")["otp_registration_verified"] is False
    ev_wrong_channel = {
        "channels": ev_ok["channels"], "synthetic": {},
        "real": {"sends": [sends[0]], "inbox_confirmations": [{**confs[0], "channel": "owner_notify_mailbox"}]},
    }
    assert evaluate_mail_owner_acceptance(probe_ok, "ok", cfg_ok, ev_wrong_channel, "ok")["otp_registration_verified"] is False

    # dc46 red case 2: synthetic-marked items inside real section must not count.
    ev_real_synth_send = {
        "channels": ev_ok["channels"], "synthetic": {},
        "real": {"sends": [{**sends[0], "synthetic": True}], "inbox_confirmations": [confs[0]]},
    }
    out_synth_send = evaluate_mail_owner_acceptance(probe_ok, "ok", cfg_ok, ev_real_synth_send, "ok")
    assert out_synth_send["otp_registration_verified"] is False
    assert out_synth_send["event_verification"]["otp_registration"]["ses_accepted"] is False
    assert out_synth_send["synthetic_marked_items_in_real_rejected"] is True
    ev_real_synth_conf = {
        "channels": ev_ok["channels"], "synthetic": {},
        "real": {"sends": [sends[0]], "inbox_confirmations": [{**confs[0], "synthetic": True}]},
    }
    out_synth_conf = evaluate_mail_owner_acceptance(probe_ok, "ok", cfg_ok, ev_real_synth_conf, "ok")
    assert out_synth_conf["otp_registration_verified"] is False
    assert out_synth_conf["event_verification"]["otp_registration"]["ses_accepted"] is True

    # Synthetic-only section never verifies real events; OTP reg/relogin and public/private are separate.
    ev_synth = {
        "channels": ev_ok["channels"],
        "synthetic": {"sends": sends, "inbox_confirmations": confs},
        "real": {"sends": [sends[0]], "inbox_confirmations": [confs[0]]},
    }
    sy = evaluate_mail_owner_acceptance(probe_ok, "ok", cfg_ok, ev_synth, "ok")
    assert sy["synthetic_receipts_present"] is True
    assert sy["otp_registration_verified"] is True and sy["otp_relogin_verified"] is False
    assert sy["public_message_notification_verified"] is False and sy["private_clue_notification_verified"] is False

    # Trusted non-human source works when linked by actual source ID/channel.
    ev_mailbox_source = {
        "channels": ev_ok["channels"], "synthetic": {},
        "real": {
            "sends": [sends[0]],
            "inbox_confirmations": [
                {**confs[0], "source": "provider_inbox_receipt", "source_id": "provider-receipt-1"},
            ],
        },
    }
    assert evaluate_mail_owner_acceptance(probe_ok, "ok", cfg_ok, ev_mailbox_source, "ok")["otp_registration_verified"] is True

    # Config source status: missing file vs format error vs absent field; owner GitHub ID and empty required value not ready.
    with tempfile.TemporaryDirectory() as td:
        cfg_missing = read_mail_owner_config_presence(str(Path(td) / "missing.env"))
        assert cfg_missing["source_status"] == "missing_file" and cfg_missing["fields"]["OWNER_NOTIFY_EMAIL"] == "unknown"
        bad = Path(td) / "bad.env"
        bad.write_text("not-an-assignment\n", encoding="utf-8")
        cfg_bad = read_mail_owner_config_presence(str(bad))
        assert cfg_bad["source_status"] == "format_error" and cfg_bad["fields"]["OWNER_NOTIFY_EMAIL"] == "unknown"
        okf = Path(td) / "ok.env"
        okf.write_text("OTHER_KEY=synthetic\n", encoding="utf-8")
        cfg_absent = read_mail_owner_config_presence(str(okf))
        assert cfg_absent["source_status"] == "ok" and cfg_absent["fields"]["OWNER_NOTIFY_EMAIL"] == "absent"
        _, pstat = load_mail_owner_json(str(Path(td) / "missing.json"))
        assert pstat == "missing_file"
    cfg_no_gh = {
        "source_status": "ok",
        "fields": {**{k: "present_non_empty" for k in MAIL_OWNER_CONFIG_KEYS}, "OWNER_ADMIN_GITHUB_ID": "absent"},
        "values_emitted": False,
    }
    neg_gh = evaluate_mail_owner_acceptance(probe_ok, "ok", cfg_no_gh, ev_ok, "ok")
    assert neg_gh["owner_fields_ready"] is False and neg_gh["notification_available"] is False
    cfg_empty = {
        "source_status": "ok",
        "fields": {**{k: "present_non_empty" for k in MAIL_OWNER_CONFIG_KEYS}, "OWNER_ADMIN_PASSWORD": "present_empty"},
        "values_emitted": False,
    }
    neg_empty = evaluate_mail_owner_acceptance(probe_ok, "ok", cfg_empty, ev_ok, "ok")
    assert neg_empty["owner_fields_ready"] is False and neg_empty["config_fields_present"]["OWNER_ADMIN_PASSWORD"] is False
    neg_ev_missing = evaluate_mail_owner_acceptance(probe_ok, "ok", cfg_ok, {}, "missing_file")
    assert neg_ev_missing["source_status"]["evidence"] == "missing_file" and neg_ev_missing["otp_registration_verified"] is False

    print(json.dumps({
        "self_test": "PASS", "cases": "positive+negative+dc46-red",
        "synthetic_only": True, "values_emitted": False,
    }))
    return 0


def run_mail_owner_acceptance(config_path=None, public_probe_path=None,
                              evidence_path=None, out=None) -> int:
    cfg = read_mail_owner_config_presence(config_path)
    probe, probe_source = load_mail_owner_json(public_probe_path)
    ev, ev_source = load_mail_owner_json(evidence_path)
    result = evaluate_mail_owner_acceptance(probe, probe_source, cfg, ev, ev_source)
    print(json.dumps(result, ensure_ascii=True), file=sys.stdout if out is None else out)
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Read-only environment preflight")
    parser.add_argument("--env-file", type=Path, default=DEFAULT_ENV_FILE)
    parser.add_argument("--mail-owner-self-test", action="store_true",
                        help="run offline synthetic mail/Owner acceptance self-test")
    parser.add_argument("--mail-owner-config", type=Path,
                        help="protected env file to check for key presence only")
    parser.add_argument("--mail-owner-public-probe", type=Path,
                        help="JSON file with anonymous /api/auth/session observation")
    parser.add_argument("--mail-owner-evidence", type=Path,
                        help="JSON file with synthetic/real mail evidence")
    args = parser.parse_args(argv)
    if args.mail_owner_self_test:
        return mail_owner_self_test()
    if args.mail_owner_config or args.mail_owner_public_probe or args.mail_owner_evidence:
        return run_mail_owner_acceptance(
            args.mail_owner_config, args.mail_owner_public_probe,
            args.mail_owner_evidence,
        )
    return run(env_file=args.env_file)


if __name__ == "__main__":
    raise SystemExit(main())
