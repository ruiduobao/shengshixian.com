"""本机只读拓扑叠加（原始目录与提案库只读；不提供任何写入路由）。

仅暴露公开只读接口：

    GET /api/topology?year=YYYY&level=province|prefecture|county&province=all|六位

返回叠加本地已采纳拓扑修订后的 GeoJSON ``FeatureCollection``。不需要登录、
Cookie、会话或审核口令，也不创建会话密钥/秘密文件。旧的本机提案提交
（POST /api/topology）与审核（/api/topology/reviews）已退役，写入统一由
新版 Worker（cloud/worker.mjs）承载。

``_connect``/``_check_base(bind=True)`` 等写入辅助仅保留供既有本地数据夹具
测试使用，HTTP handler 永不调用。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import catalog
import proposals


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def _connect():
    """测试夹具用：在本地提案库创建拓扑叠加表（HTTP 路由不会调用）。"""
    path = proposals.db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(path), timeout=10)
    db.row_factory = sqlite3.Row
    db.executescript('''
    CREATE TABLE IF NOT EXISTS local_topology_features (
      year INTEGER NOT NULL, level TEXT NOT NULL, province TEXT NOT NULL,
      feature_id TEXT NOT NULL, feature TEXT, version INTEGER NOT NULL, neighbors TEXT NOT NULL,
      PRIMARY KEY(year, level, province, feature_id));
    CREATE TABLE IF NOT EXISTS local_topology_proposals (
      id INTEGER PRIMARY KEY AUTOINCREMENT, author TEXT NOT NULL, year INTEGER NOT NULL,
      level TEXT NOT NULL, province TEXT NOT NULL, reason TEXT NOT NULL, source TEXT NOT NULL,
      status TEXT NOT NULL, changes TEXT NOT NULL, neighbors TEXT NOT NULL, old_neighbors TEXT NOT NULL,
      created_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS local_topology_events (
      id INTEGER PRIMARY KEY AUTOINCREMENT, proposal_id INTEGER NOT NULL, actor TEXT NOT NULL,
      decision TEXT NOT NULL, reason TEXT NOT NULL, created_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS local_topology_bases (
      year INTEGER NOT NULL, level TEXT NOT NULL, province TEXT NOT NULL, digest TEXT NOT NULL,
      PRIMARY KEY(year,level,province));
    ''')
    return db


def _digest(features):
    text = json.dumps(features, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _check_base(db, scope, features, bind=False):
    has_table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='local_topology_bases'").fetchone()
    row = db.execute('SELECT digest FROM local_topology_bases WHERE year=? AND level=? AND province=?', scope).fetchone() if has_table else None
    if row:
        if row[0] != _digest(features):
            raise FileExistsError('拓扑底图已变化，不能套用既有提案')
        return
    for table in ('local_topology_features', 'local_topology_proposals'):
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
            if scope[1] == 'province':
                sql, args = ' WHERE year=? AND level=? LIMIT 1', scope[:2]
            else:
                sql, args = ' WHERE year=? AND level=? AND province=? LIMIT 1', scope
            if db.execute('SELECT 1 FROM ' + table + sql, args).fetchone():
                raise FileExistsError('既有拓扑记录缺少底图指纹，不能安全套用')
    if bind:
        db.execute('INSERT INTO local_topology_bases VALUES(?,?,?,?)', (*scope, _digest(features)))


def _read_rows(year, level, province, features, validate_base=True):
    path = proposals.db_path()
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=10)) as db:
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='local_topology_features'").fetchone()
        if not exists:
            return []
        if validate_base:
            _check_base(db, (year, level, province), features)
        return db.execute('SELECT feature_id, feature, version, province FROM local_topology_features WHERE year=? AND level=? AND province=?', (year, level, province)).fetchall()


def overlay_features(year, level, province, features, include_version=True, validate_base=True):
    if level == 'province' and province != 'all':
        raise ValueError('省级拓扑范围必须为 all')
    rows = _read_rows(year, level, province, features, validate_base=validate_base)
    changed = {row[0]: (json.loads(row[1]) if row[1] else None, row[2]) for row in rows}
    result = []
    for feature in features:
        fid = str(feature['properties']['featureId'])
        if fid not in changed:
            if include_version:
                props = {key: feature['properties'].get(key) for key in catalog.PROPERTY_FIELDS}
                props['version'] = 0
                result.append({'type': 'Feature', 'properties': props, 'geometry': feature['geometry']})
            else:
                result.append(feature)
            continue
        item, version = changed.pop(fid)
        if item is not None:
            item = json.loads(_json(item))
            item['properties'] = {key: item['properties'].get(key) for key in catalog.PROPERTY_FIELDS}
            if include_version:
                item['properties']['version'] = version
            result.append(item)
    for item, version in changed.values():
        if item is not None:
            item['properties'] = {key: item['properties'].get(key) for key in catalog.PROPERTY_FIELDS}
            if include_version:
                item['properties']['version'] = version
            result.append(item)
    return result


def _scope(data):
    year = proposals._parse_year(data.get('year'))
    level, province = data.get('level'), data.get('province')
    if year is None or level not in catalog.LEVELS or not isinstance(province, str):
        raise ValueError('年份、级别或省份无效')
    six_digits = len(province) == 6 and all('0' <= ch <= '9' for ch in province)
    if not (six_digits or (province == 'all' and level == 'province')):
        raise ValueError('省份无效')
    return year, level, 'all' if level == 'province' else province


def handle(handler, path, query):
    """只读公开面：GET /api/topology（无需凭据/Cookie/会话）。"""
    if not isinstance(path, str):
        return False
    if path.rstrip('/') != '/api/topology':
        return False
    method = str(getattr(handler, 'command', 'GET') or 'GET').upper()
    if method not in ('GET', 'HEAD'):
        catalog._send_json(
            handler, 405, {'error': '仅支持 GET 请求'}, {'Allow': 'GET, HEAD'}
        )
        return True
    try:
        if getattr(handler, 'client_address', None) is not None and not catalog._is_local(handler):
            catalog._send_json(handler, 403, {'error': '仅允许本机回环访问'})
            return True
        scope = _scope({k: catalog._q(query, k) for k in ('year', 'level', 'province')})
        features = overlay_features(*scope, catalog.load_features(*scope))
        catalog._send_json(handler, 200, {'type': 'FeatureCollection', 'features': features})
    except ValueError as exc:
        catalog._send_json(handler, 400, {'error': str(exc)})
    except FileExistsError as exc:
        catalog._send_json(handler, 409, {'error': str(exc)})
    except (OSError, sqlite3.Error, RuntimeError):
        catalog._send_json(handler, 503, {'error': '拓扑服务暂不可用'})
    return True
