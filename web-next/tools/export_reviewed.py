"""Export accepted attribute proposals as a versioned, read-only JSON snapshot.

The source may be either:

* the local ``runtime/proposals.sqlite`` schema (``proposals`` plus optional
  ``site_review_state`` / ``site_review_event`` tables), or
* a SQLite export of the D1 collaboration schema (``web_proposals`` plus
  optional ``web_review_events``).

Both the proposal source and the CTAmap catalog baseline are opened with
SQLite ``mode=ro`` and ``PRAGMA query_only=ON``.  No source database is ever
written.  Output files are created exclusively and never overwrite existing
files.

Published entries are attribute-only patches (name/code/note).  Geometry is
never published because no topology verification result is stored with a
proposal.  Private review data (owners, actors, request identifiers and
free-text reasons/sources) is intentionally omitted from both artifacts.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DB_ENV_VAR = "CTAMAP_PROPOSALS_DB"
DEFAULT_DB_PATH = PROJECT_ROOT / "runtime" / "proposals.sqlite"

SCHEMA_VERSION = 1
SOURCE_FORMATS = ("auto", "local", "d1")
ATTRIBUTE_FIELDS = ("name", "code", "note")

FIELD_KEYS = {
    "name": ("name", "NAME", "Name", "名称", "featureName"),
    "code": ("code", "CODE", "Code", "adcode", "ADCODE", "adcode2020"),
    "note": ("note", "NOTE", "Note", "备注", "remark", "REMARK", "remarks"),
}

_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class ExportError(Exception):
    """User-facing export error; messages never include row payloads."""


def _utc_now() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _default_version() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _absolute_path(value) -> Path:
    if value is None or str(value).strip() == "":
        raise ExportError("路径不能为空")
    return Path(os.path.abspath(os.fspath(value))).resolve()


def _json_bytes(payload) -> bytes:
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    return (text + "\n").encode("utf-8")


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _stringify(value):
    """Mirror proposal old-value normalisation used when proposals were made."""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return str(value)


def _connect_readonly(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise ExportError(f"SQLite 文件不存在：{path}")
    uri = path.as_uri() + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=10)
    except sqlite3.Error as exc:
        raise ExportError(f"无法以只读方式打开 SQLite：{path.name}") from exc
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
    except sqlite3.Error:
        conn.close()
        raise
    return conn


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone()
    return row is not None


def _table_columns(conn: sqlite3.Connection, name: str) -> set[str]:
    return {row[1] for row in conn.execute(f'PRAGMA table_info("{name}")')}


def _require_columns(conn: sqlite3.Connection, table: str, required) -> set[str]:
    if not _table_exists(conn, table):
        raise ExportError(f"缺少数据表：{table}")
    columns = _table_columns(conn, table)
    missing = sorted(set(required) - columns)
    if missing:
        raise ExportError(f"数据表 {table} 缺少字段：{', '.join(missing)}")
    return columns


def _detect_format(conn: sqlite3.Connection, requested: str) -> str:
    has_local = _table_exists(conn, "proposals")
    has_d1 = _table_exists(conn, "web_proposals")
    if requested == "local":
        if not has_local:
            raise ExportError("来源中缺少本机 proposals 表")
        return "local"
    if requested == "d1":
        if not has_d1:
            raise ExportError("来源中缺少 D1 web_proposals 表")
        return "d1"
    if has_local and has_d1:
        raise ExportError("来源同时包含本机与 D1 提案表，请用 --format 指定格式")
    if has_local:
        return "local"
    if has_d1:
        return "d1"
    raise ExportError("来源中未找到 proposals 或 web_proposals 数据表")


def _proposal_stub(proposal: dict) -> dict:
    return {
        "proposalId": proposal["id"],
        "featureId": proposal["featureId"],
        "field": proposal["field"],
        "year": proposal["year"],
        "level": proposal["level"],
        "province": proposal["province"],
    }


def _conflict(proposal: dict, issue: str, details: dict | None = None) -> dict:
    item = _proposal_stub(proposal)
    item["issue"] = issue
    if details:
        item.update(details)
    return item


def _withdrawn(proposal: dict, cause: str = "review_reverted") -> dict:
    item = _proposal_stub(proposal)
    item["cause"] = cause
    return item


def _geometry_item(proposal: dict) -> dict:
    item = _proposal_stub(proposal)
    item["field"] = "geometry"
    item["cause"] = "geometry_topology_unverified"
    return item


def _row_proposal(row) -> dict:
    return {
        "id": row["id"],
        "year": row["year"],
        "level": row["level"],
        "province": row["province"],
        "featureId": row["feature_id"],
        "field": row["field"],
        "oldValue": row["old_value"],
        "newValue": row["new_value"],
        "reviewedAt": None,
    }


def _latest_events(conn: sqlite3.Connection, table: str, primary_key: str | None):
    """Return latest event per proposal, or None when the table is absent."""
    if not _table_exists(conn, table):
        return None
    columns = _table_columns(conn, table)
    required = {"proposal_id", "action", "new_status"}
    missing = sorted(required - columns)
    if missing:
        raise ExportError(f"审阅事件表 {table} 缺少字段：{', '.join(missing)}")
    if primary_key is None or primary_key not in columns:
        for candidate in ("event_id", "id"):
            if candidate in columns:
                primary_key = candidate
                break
        else:
            raise ExportError(f"审阅事件表 {table} 缺少事件顺序字段")
    selected = ["proposal_id", "action", "new_status"]
    if "created_at" in columns:
        selected.append("created_at")
    sql = (
        f'SELECT {", ".join(selected)} FROM "{table}" '
        f'ORDER BY "{primary_key}"'
    )
    latest = {}
    for row in conn.execute(sql):
        latest[row["proposal_id"]] = {
            "action": row["action"],
            "newStatus": row["new_status"],
            "createdAt": row["created_at"] if "created_at" in selected else None,
        }
    return latest


def _review_content_hash(row, columns: set[str]) -> str | None:
    names = (
        "id",
        "year",
        "level",
        "province",
        "feature_id",
        "name",
        "field",
        "old_value",
        "new_value",
        "reason",
        "source",
        "dedupe_key",
        "created_at",
    )
    if not all(name in columns for name in names):
        return None
    material = [row[name] for name in names]
    text = json.dumps(
        material, ensure_ascii=False, separators=(",", ":"), default=str
    )
    return _sha256_hex(text.encode("utf-8"))


def _load_local(conn: sqlite3.Connection):
    columns = _require_columns(
        conn,
        "proposals",
        (
            "id",
            "year",
            "level",
            "province",
            "feature_id",
            "field",
            "old_value",
            "new_value",
            "status",
        ),
    )
    optional_content = (
        "name",
        "reason",
        "source",
        "dedupe_key",
        "created_at",
    )
    selected = [
        "id",
        "year",
        "level",
        "province",
        "feature_id",
        "field",
        "old_value",
        "new_value",
        "status",
    ] + [name for name in optional_content if name in columns]
    rows = conn.execute(
        f'SELECT {", ".join(selected)} FROM proposals '
        "WHERE status = 'accepted' ORDER BY id"
    ).fetchall()

    states = {}
    if _table_exists(conn, "site_review_state"):
        state_columns = _table_columns(conn, "site_review_state")
        required = {"proposal_id", "status"}
        missing = sorted(required - state_columns)
        if missing:
            raise ExportError(
                "审阅状态表 site_review_state 缺少字段：" + ", ".join(missing)
            )
        state_selected = ["proposal_id", "status"]
        for name in ("content_hash", "reviewed_at"):
            if name in state_columns:
                state_selected.append(name)
        for row in conn.execute(
            f'SELECT {", ".join(state_selected)} FROM site_review_state'
        ):
            states[row["proposal_id"]] = {
                "status": row["status"],
                "content_hash": row["content_hash"]
                if "content_hash" in state_selected
                else None,
                "reviewed_at": row["reviewed_at"]
                if "reviewed_at" in state_selected
                else None,
            }

    latest_events = _latest_events(conn, "site_review_event", "event_id")
    candidates = []
    conflicts = []
    withdrawn = []
    accepted_count = len(rows)

    for row in rows:
        proposal = _row_proposal(row)
        proposal_id = proposal["id"]
        state = states.get(proposal_id)
        latest = latest_events.get(proposal_id) if latest_events is not None else None

        if latest is not None and latest["createdAt"]:
            proposal["reviewedAt"] = latest["createdAt"]

        invalid = False
        if state is not None:
            if state["status"] != "accepted":
                conflicts.append(
                    _conflict(
                        proposal,
                        "review_state_mismatch",
                        {"reviewState": state["status"]},
                    )
                )
                invalid = True
            elif state["content_hash"]:
                actual_hash = _review_content_hash(row, columns)
                if actual_hash is None:
                    conflicts.append(
                        _conflict(proposal, "review_content_unverifiable")
                    )
                    invalid = True
                elif actual_hash != state["content_hash"]:
                    conflicts.append(_conflict(proposal, "stale_review"))
                    invalid = True
            if state["reviewed_at"]:
                proposal["reviewedAt"] = state["reviewed_at"]

        if (
            latest is not None
            and (latest["action"] == "revert" or latest["newStatus"] != "accepted")
        ):
            conflicts.append(
                _conflict(
                    proposal,
                    "review_history_conflict",
                    {
                        "latestAction": latest["action"],
                        "latestStatus": latest["newStatus"],
                    },
                )
            )
            if latest["action"] == "revert":
                withdrawn.append(_withdrawn(proposal))
            invalid = True

        if not invalid:
            candidates.append(proposal)

    if latest_events is not None:
        non_accepted = conn.execute(
            "SELECT id, year, level, province, feature_id, field, status "
            "FROM proposals WHERE status <> 'accepted' ORDER BY id"
        ).fetchall()
        for row in non_accepted:
            latest = latest_events.get(row["id"])
            if latest is not None and latest["action"] == "revert":
                proposal = {
                    "id": row["id"],
                    "year": row["year"],
                    "level": row["level"],
                    "province": row["province"],
                    "featureId": row["feature_id"],
                    "field": row["field"],
                    "reviewedAt": latest["createdAt"],
                }
                withdrawn.append(_withdrawn(proposal))

    return accepted_count, candidates, conflicts, withdrawn


def _load_d1(conn: sqlite3.Connection):
    columns = _require_columns(
        conn,
        "web_proposals",
        (
            "id",
            "year",
            "level",
            "province",
            "feature_id",
            "field",
            "old_value",
            "new_value",
            "status",
        ),
    )
    selected = [
        "id",
        "year",
        "level",
        "province",
        "feature_id",
        "field",
        "old_value",
        "new_value",
        "status",
    ]
    if "reviewed_at" in columns:
        selected.append("reviewed_at")
    rows = conn.execute(
        f'SELECT {", ".join(selected)} FROM web_proposals '
        "WHERE status = 'accepted' ORDER BY id"
    ).fetchall()

    latest_events = _latest_events(conn, "web_review_events", "id")
    candidates = []
    conflicts = []
    withdrawn = []
    accepted_count = len(rows)

    for row in rows:
        proposal = _row_proposal(row)
        if "reviewed_at" in selected:
            proposal["reviewedAt"] = row["reviewed_at"]
        latest = (
            latest_events.get(proposal["id"]) if latest_events is not None else None
        )
        if (
            latest is not None
            and (latest["action"] == "revert" or latest["newStatus"] != "accepted")
        ):
            conflicts.append(
                _conflict(
                    proposal,
                    "review_history_conflict",
                    {
                        "latestAction": latest["action"],
                        "latestStatus": latest["newStatus"],
                    },
                )
            )
            if latest["action"] == "revert":
                withdrawn.append(_withdrawn(proposal))
            continue
        if not proposal["reviewedAt"] and latest is not None:
            proposal["reviewedAt"] = latest["createdAt"]
        candidates.append(proposal)

    if latest_events is not None:
        non_accepted = conn.execute(
            "SELECT id, year, level, province, feature_id, field, status "
            "FROM web_proposals WHERE status <> 'accepted' ORDER BY id"
        ).fetchall()
        for row in non_accepted:
            latest = latest_events.get(row["id"])
            if latest is not None and latest["action"] == "revert":
                proposal = {
                    "id": row["id"],
                    "year": row["year"],
                    "level": row["level"],
                    "province": row["province"],
                    "featureId": row["feature_id"],
                    "field": row["field"],
                    "reviewedAt": latest["createdAt"],
                }
                withdrawn.append(_withdrawn(proposal))

    return accepted_count, candidates, conflicts, withdrawn


class _BaselineReader:
    """Read baseline feature properties by featureId, with cache."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.cache = {}
        _require_columns(
            conn,
            "feature",
            ("year", "level", "province", "feature_id", "properties"),
        )

    def lookup(self, feature_id: str) -> dict:
        if feature_id in self.cache:
            return self.cache[feature_id]
        rows = self.conn.execute(
            "SELECT year, level, province, feature_id, properties "
            "FROM feature WHERE feature_id = ?",
            (feature_id,),
        ).fetchall()
        if not rows:
            result = {"status": "missing"}
        elif len(rows) > 1:
            result = {"status": "invalid", "issue": "ambiguous_baseline_feature"}
        else:
            row = rows[0]
            try:
                properties = json.loads(row["properties"])
            except (TypeError, ValueError):
                properties = None
            if not isinstance(properties, dict):
                result = {"status": "invalid", "issue": "invalid_baseline_properties"}
            else:
                prop_id = properties.get("featureId")
                if prop_id is not None and str(prop_id) != feature_id:
                    result = {
                        "status": "invalid",
                        "issue": "baseline_feature_id_mismatch",
                    }
                else:
                    values = {
                        field: _pick_baseline_value(properties, field)
                        for field in ATTRIBUTE_FIELDS
                    }
                    result = {
                        "status": "ok",
                        "record": {
                            "year": row["year"],
                            "level": row["level"],
                            "province": row["province"],
                            "featureId": row["feature_id"],
                            "values": values,
                        },
                    }
        self.cache[feature_id] = result
        return result


def _pick_baseline_value(properties: dict, field: str):
    for key in FIELD_KEYS[field]:
        if key in properties and properties[key] is not None:
            return _stringify(properties[key])
    return None


def _change_id(feature_id: str, field: str) -> str:
    return f"attr:{feature_id}:{field}"


def _build_snapshot(
    source_conn: sqlite3.Connection,
    source_format: str,
    baseline: _BaselineReader,
    version: str,
    generated_at: str,
) -> dict:
    if source_format == "local":
        accepted_count, candidates, conflicts, withdrawn = _load_local(source_conn)
        provenance_format = "local-sqlite"
    else:
        accepted_count, candidates, conflicts, withdrawn = _load_d1(source_conn)
        provenance_format = "d1-export-sqlite"

    geometry_withheld = []
    groups = {}

    for proposal in candidates:
        field = proposal["field"]
        if field == "geometry":
            geometry_withheld.append(_geometry_item(proposal))
            continue
        if field not in ATTRIBUTE_FIELDS:
            conflicts.append(_conflict(proposal, "unsupported_field"))
            continue
        new_value = proposal["newValue"]
        if not isinstance(new_value, str) or not new_value.strip():
            conflicts.append(_conflict(proposal, "invalid_new_value"))
            continue

        result = baseline.lookup(proposal["featureId"])
        if result["status"] == "missing":
            conflicts.append(_conflict(proposal, "missing_baseline_feature"))
            continue
        if result["status"] != "ok":
            conflicts.append(
                _conflict(
                    proposal,
                    "invalid_baseline",
                    {"baselineIssue": result.get("issue", "invalid_baseline")},
                )
            )
            continue
        record = result["record"]
        if (
            record["year"] != proposal["year"]
            or record["level"] != proposal["level"]
            or record["province"] != proposal["province"]
        ):
            conflicts.append(
                _conflict(
                    proposal,
                    "identity_mismatch",
                    {
                        "baselineYear": record["year"],
                        "baselineLevel": record["level"],
                        "baselineProvince": record["province"],
                    },
                )
            )
            continue
        baseline_old = record["values"][field]
        if proposal["oldValue"] != baseline_old:
            conflicts.append(
                _conflict(
                    proposal,
                    "old_value_mismatch",
                    {
                        "baselineOldValue": baseline_old,
                        "proposalOldValue": proposal["oldValue"],
                    },
                )
            )
            continue
        groups.setdefault((proposal["featureId"], field), []).append(
            (proposal, record)
        )

    changes = []
    for (feature_id, field), items in sorted(groups.items()):
        values = {proposal["newValue"] for proposal, _record in items}
        if len(values) > 1:
            proposal_ids = sorted({proposal["id"] for proposal, _record in items})
            for proposal, _record in items:
                conflicts.append(
                    _conflict(
                        proposal,
                        "conflicting_accepted_proposals",
                        {"conflictingProposalIds": proposal_ids},
                    )
                )
            continue
        latest = max(
            items,
            key=lambda pair: (pair[0].get("reviewedAt") or "", pair[0]["id"]),
        )[0]
        record = items[0][1]
        proposal_ids = sorted({proposal["id"] for proposal, _record in items})
        changes.append(
            {
                "changeId": _change_id(feature_id, field),
                "featureId": feature_id,
                "year": record["year"],
                "level": record["level"],
                "province": record["province"],
                "field": field,
                "oldValue": record["values"][field],
                "newValue": latest["newValue"],
                "proposalId": latest["id"],
                "proposalIds": proposal_ids,
                "reviewedAt": latest.get("reviewedAt"),
            }
        )

    changes.sort(key=lambda item: (item["featureId"], item["field"]))
    conflicts.sort(key=lambda item: (item["proposalId"], item["issue"]))
    withdrawn.sort(key=lambda item: item["proposalId"])
    geometry_withheld.sort(key=lambda item: item["proposalId"])
    changed_features = {item["featureId"] for item in changes}

    summary = {
        "acceptedCandidates": accepted_count,
        "publishedChanges": len(changes),
        "changedFeatures": len(changed_features),
        "withdrawn": len(withdrawn),
        "conflicts": len(conflicts),
        "geometryWithheld": len(geometry_withheld),
        "geometryPublished": 0,
    }
    return {
        "schemaVersion": SCHEMA_VERSION,
        "kind": "ctamap-attribute-revision-snapshot",
        "revision": version,
        "generatedAt": generated_at,
        "provenance": {"format": provenance_format, "readOnly": True},
        "baseline": {"format": "ctamap-catalog-sqlite", "matchBy": "featureId"},
        "summary": summary,
        "changes": changes,
        "withdrawn": withdrawn,
        "conflicts": conflicts,
        "geometry": {
            "published": False,
            "topologyVerified": False,
            "withheld": geometry_withheld,
        },
    }


def _build_index(snapshot: dict, snapshot_file: str, snapshot_sha: str):
    by_feature = {}
    for change in snapshot["changes"]:
        feature_id = change["featureId"]
        entry = by_feature.setdefault(
            feature_id,
            {
                "year": change["year"],
                "level": change["level"],
                "province": change["province"],
                "changes": [],
            },
        )
        entry["changes"].append(
            {
                "changeId": change["changeId"],
                "field": change["field"],
                "oldValue": change["oldValue"],
                "newValue": change["newValue"],
                "proposalId": change["proposalId"],
                "proposalIds": list(change["proposalIds"]),
                "reviewedAt": change["reviewedAt"],
            }
        )
    for entry in by_feature.values():
        entry["changes"].sort(key=lambda item: item["field"])

    return {
        "schemaVersion": SCHEMA_VERSION,
        "kind": "ctamap-attribute-revision-index",
        "revision": snapshot["revision"],
        "generatedAt": snapshot["generatedAt"],
        "snapshot": {
            "file": snapshot_file,
            "sha256": snapshot_sha,
        },
        "baseline": dict(snapshot["baseline"]),
        "summary": dict(snapshot["summary"]),
        "byFeature": by_feature,
        "withheld": {
            "withdrawn": [dict(item) for item in snapshot["withdrawn"]],
            "conflicts": [dict(item) for item in snapshot["conflicts"]],
            "geometry": [dict(item) for item in snapshot["geometry"]["withheld"]],
        },
    }


def _write_new_file(path: Path, data: bytes) -> None:
    stream = path.open("xb")
    try:
        with stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def export_reviewed(
    db_path,
    catalog_path,
    out_dir,
    version: str | None = None,
    source_format: str = "auto",
) -> dict:
    """Create a new versioned snapshot and index without touching inputs."""
    if source_format not in SOURCE_FORMATS:
        raise ExportError("source_format 必须是 auto、local 或 d1")
    db_path = _absolute_path(db_path)
    catalog_path = _absolute_path(catalog_path)
    out_dir = _absolute_path(out_dir)
    if db_path == catalog_path:
        raise ExportError("提案库与基线目录不能是同一文件")
    if not db_path.is_file():
        raise ExportError(f"提案库不存在：{db_path}")
    if not catalog_path.is_file():
        raise ExportError(f"基线目录不存在：{catalog_path}")
    config_present = "CTAMAP_METADATA_CONSUMER_CONFIG" in os.environ
    sha_present = "CTAMAP_METADATA_CONSUMER_CONFIG_SHA256" in os.environ
    if config_present or sha_present:
        config_path = os.environ.get("CTAMAP_METADATA_CONSUMER_CONFIG", "")
        config_sha = os.environ.get("CTAMAP_METADATA_CONSUMER_CONFIG_SHA256", "")
        if not config_present or not sha_present or not config_path.strip() or not config_sha.strip():
            raise ExportError("metadata_consumer_config_incomplete")
        tools_dir = str(Path(__file__).resolve().parents[1] / "tools")
        if tools_dir not in sys.path:
            sys.path.insert(0, tools_dir)
        try:
            import native_metadata_consumer_pin as consumer_pin
            consumer_pin.verify_consumer_entry(
                "catalog", catalog_path_override=str(Path(catalog_path).resolve())
            )
        except Exception as exc:
            raise ExportError(f"metadata pin invalid: {getattr(exc, 'code', exc)}") from exc

    version = str(version).strip() if version is not None else _default_version()
    if not _VERSION_RE.match(version):
        raise ExportError(
            "version 仅允许 1-64 位字母、数字、点、下划线和连字符，且须以字母或数字开头"
        )
    snapshot_file = f"ctamap-attribute-revisions-{version}.json"
    index_file = f"ctamap-attribute-revision-index-{version}.json"
    snapshot_path = out_dir / snapshot_file
    index_path = out_dir / index_file
    for target in (snapshot_path, index_path):
        if target in (db_path, catalog_path):
            raise ExportError("输出文件不能覆盖输入文件")
    if snapshot_path.exists() or index_path.exists():
        raise FileExistsError("目标版本文件已存在，拒绝覆盖")

    generated_at = _utc_now()
    with closing(_connect_readonly(db_path)) as source_conn:
        with closing(_connect_readonly(catalog_path)) as baseline_conn:
            detected = _detect_format(source_conn, source_format)
            baseline = _BaselineReader(baseline_conn)
            snapshot = _build_snapshot(
                source_conn, detected, baseline, version, generated_at
            )

    snapshot_data = _json_bytes(snapshot)
    snapshot_sha = _sha256_hex(snapshot_data)
    index = _build_index(snapshot, snapshot_file, snapshot_sha)
    index_data = _json_bytes(index)

    out_dir.mkdir(parents=True, exist_ok=True)
    if snapshot_path.exists() or index_path.exists():
        raise FileExistsError("目标版本文件已存在，拒绝覆盖")

    snapshot_written = False
    try:
        _write_new_file(snapshot_path, snapshot_data)
        snapshot_written = True
        _write_new_file(index_path, index_data)
    except BaseException:
        if snapshot_written:
            try:
                snapshot_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise

    return {
        "revision": version,
        "snapshot": {
            "file": snapshot_file,
            "path": str(snapshot_path),
            "sha256": snapshot_sha,
            "bytes": len(snapshot_data),
        },
        "index": {
            "file": index_file,
            "path": str(index_path),
            "sha256": _sha256_hex(index_data),
            "bytes": len(index_data),
        },
        "summary": dict(snapshot["summary"]),
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Read-only export of accepted attribute proposals to versioned "
            "JSON snapshot and change index files"
        )
    )
    parser.add_argument(
        "--db",
        "--proposals-db",
        dest="db",
        default=None,
        help=(
            "本机提案库或 D1 导出 SQLite（默认读取 CTAMAP_PROPOSALS_DB，"
            "否则 runtime/proposals.sqlite）"
        ),
    )
    parser.add_argument(
        "--catalog",
        "--baseline",
        dest="catalog",
        default=None,
        help="真实基线目录 SQLite（默认读取 CTAMAP_CATALOG 路径配置）",
    )
    parser.add_argument(
        "--out-dir",
        "--output-dir",
        dest="out_dir",
        required=True,
        help="新快照与索引的输出目录（文件已存在时拒绝覆盖）",
    )
    parser.add_argument(
        "--version",
        default=None,
        help="版本标识，写入文件名与 JSON；省略时使用 UTC 时间戳",
    )
    parser.add_argument(
        "--format",
        dest="source_format",
        choices=SOURCE_FORMATS,
        default="auto",
        help="提案库格式：auto、local 或 d1",
    )
    return parser


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        db_path = args.db
        if not db_path:
            db_path = os.environ.get(DB_ENV_VAR) or DEFAULT_DB_PATH
        catalog_path = args.catalog
        if not catalog_path:
            if str(PROJECT_ROOT) not in sys.path:
                sys.path.insert(0, str(PROJECT_ROOT))
            import local_paths

            catalog_path = local_paths.get_path("CTAMAP_CATALOG")
        report = export_reviewed(
            db_path,
            catalog_path,
            args.out_dir,
            version=args.version,
            source_format=args.source_format,
        )
    except (
        ExportError,
        OSError,
        sqlite3.Error,
        ValueError,
        RuntimeError,
    ) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
