"""本机拓扑提案和版本化叠加；原始目录始终只读。"""
import hashlib
import hmac
import json
import os
import threading
import re
import secrets
import sqlite3
import subprocess
import sys
from contextlib import closing
from http.cookies import SimpleCookie
from pathlib import Path

import catalog
import proposals
import review

CLI = Path(__file__).resolve().parent.parent / 'cloud' / 'topology-cli.mjs'
COOKIE = 'ctamap_topology_session'
_SESSION_LOCK = threading.Lock()


def _session_key():
    path = review.secret_path().with_name(review.secret_path().name + '.session-key')
    with _SESSION_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(secrets.token_bytes(32))
                stream.flush()
                os.fsync(stream.fileno())
        key = path.read_bytes()
        if len(key) != 32:
            raise RuntimeError('会话密钥不可用')
        return key


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def _connect():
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


def _session(handler):
    session_key = _session_key()
    cookie = SimpleCookie()
    try:
        cookie.load(proposals._header(handler.headers, 'Cookie') or '')
        value = cookie[COOKIE].value
        sid, signature = value.split('.', 1)
        expected = hmac.new(session_key, sid.encode(), hashlib.sha256).hexdigest()
        if re.fullmatch(r'[0-9a-f]{64}', sid) and hmac.compare_digest(signature, expected):
            return sid, None
    except (KeyError, ValueError):
        pass
    sid = secrets.token_hex(32)
    signature = hmac.new(session_key, sid.encode(), hashlib.sha256).hexdigest()
    return sid, f'{COOKIE}={sid}.{signature}; Path=/; HttpOnly; SameSite=Strict'


def _send(handler, status, payload, cookie=None):
    proposals._send_json(handler, status, payload, {'Set-Cookie': cookie} if cookie else None)


def _scope(data):
    year = proposals._parse_year(data.get('year'))
    level, province = data.get('level'), data.get('province')
    if year is None or level not in catalog.LEVELS or not isinstance(province, str):
        raise ValueError('年份、级别或省份无效')
    if not (re.fullmatch(r'[0-9]{6}', province) or (province == 'all' and level == 'province')):
        raise ValueError('省份无效')
    return year, level, 'all' if level == 'province' else province


def _versions(db, scope, changes, adjustment=0):
    for change in changes:
        row = db.execute('SELECT version FROM local_topology_features WHERE year=? AND level=? AND province=? AND feature_id=?', (*scope, change['id'])).fetchone()
        if (row[0] if row else 0) != change['version'] + adjustment:
            raise FileExistsError('要素版本冲突')


def _base_neighbors(features):
    """按线段包围盒索引候选，再采用拓扑核心相同的共线和重叠判断。"""
    try:
        from shapely.geometry import LineString, box
        from shapely.strtree import STRtree
    except ImportError as exc:
        raise RuntimeError('初始化拓扑邻接需要 Shapely') from exc
    ids = [f['properties']['featureId'] for f in features]
    neighbors = {fid: set() for fid in ids}
    segments, owners, lines = [], [], []
    for owner, feature in enumerate(features):
        geometry = feature['geometry']
        polygons = [geometry['coordinates']] if geometry['type'] == 'Polygon' else geometry['coordinates']
        for polygon in polygons:
            for ring in polygon:
                for a, b in zip(ring, ring[1:]):
                    a, b = tuple(a[:2]), tuple(b[:2])
                    if a != b:
                        segments.append((a, b))
                        owners.append(owner)
                        lines.append(LineString((a, b)))
    tree = STRtree(lines)

    def collinear(a, b, c):
        x = (b[0] - a[0]) * (c[1] - a[1])
        y = (b[1] - a[1]) * (c[0] - a[0])
        error = sys.float_info.epsilon * 8 * (abs(x) + abs(y) +
            (abs(b[0] - a[0]) + abs(c[0] - a[0])) * max(abs(a[1]), abs(b[1]), abs(c[1])) +
            (abs(b[1] - a[1]) + abs(c[1] - a[1])) * max(abs(a[0]), abs(b[0]), abs(c[0])))
        return abs(x - y) <= error

    for i, line in enumerate(lines):
        a, b = segments[i]
        owner = owners[i]
        # 扩展候选包围盒以容纳核心使用的浮点误差；最终判定仍由 collinear 完成。
        xmin, ymin, xmax, ymax = line.bounds
        margin = 16 * sys.float_info.epsilon * max(1, abs(xmin), abs(ymin), abs(xmax), abs(ymax))
        for candidate in tree.query(box(xmin - margin, ymin - margin, xmax + margin, ymax + margin)):
            j = int(candidate)
            other = owners[j]
            if j <= i or owner == other or ids[other] in neighbors[ids[owner]]:
                continue
            c, d = segments[j]
            if not collinear(a, b, c) or not collinear(a, b, d):
                continue
            axis = 0 if a[0] != b[0] else 1
            if max(min(a[axis], b[axis]), min(c[axis], d[axis])) < min(max(a[axis], b[axis]), max(c[axis], d[axis])):
                neighbors[ids[owner]].add(ids[other])
                neighbors[ids[other]].add(ids[owner])
    return {fid: sorted(values) for fid, values in neighbors.items()}


def _missing_features(scope, ids):
    path = proposals.db_path()
    if not path.is_file():
        return set(ids)
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=10)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='local_topology_features'").fetchone():
            return set(ids)
        present = {row[0] for row in db.execute('SELECT feature_id FROM local_topology_features WHERE year=? AND level=? AND province=?', scope)}
    return set(ids) - present


def _submit(handler, data, author):
    if set(data) != {'year', 'level', 'province', 'selectedId', 'ops', 'versions', 'reason', 'source'}:
        raise ValueError('字段不完整或包含不支持的字段')
    scope = _scope(data)
    if not isinstance(data['selectedId'], str) or not isinstance(data['ops'], list) or not isinstance(data['versions'], dict):
        raise ValueError('拓扑操作无效')
    for key, limit in [('reason', 1000), ('source', 200)]:
        if not isinstance(data[key], str) or not data[key].strip() or len(data[key]) > limit:
            raise ValueError(key + ' 无效')
    base = catalog.load_features(*scope)
    features = overlay_features(*scope, base)
    current = {str(f['properties']['featureId']): f for f in features}
    versions = data['versions']
    if any(not isinstance(k, str) or type(v) is not int or v < 0 or k not in current or current[k]['properties']['version'] != v for k, v in versions.items()):
        raise FileExistsError('要素版本冲突')
    if data['selectedId'] not in current:
        raise ValueError('目标要素不存在')
    request = {'features': features, 'selectedId': data['selectedId'], 'ops': data['ops'], 'versions': versions}
    try:
        proc = subprocess.run(['node', str(CLI)], input=_json(request), text=True, encoding='utf-8', capture_output=True, timeout=120, cwd=str(CLI.parent))
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError('拓扑校验程序不可用') from exc
    if proc.returncode:
        raise ValueError('拓扑校验失败')
    result = json.loads(proc.stdout)
    changes, neighbors = result['changes'], result['neighbors']
    if not isinstance(changes, list) or not changes or not isinstance(neighbors, dict):
        raise ValueError('拓扑校验结果无效')
    seen = set()
    for change in changes:
        if not isinstance(change, dict) or set(change) != {'id', 'before', 'after', 'version'}:
            raise ValueError('拓扑变更无效')
        fid = change['id']
        if not isinstance(fid, str) or fid in seen or type(change['version']) is not int or change['version'] < 0:
            raise ValueError('拓扑变更版本无效')
        seen.add(fid)
        before = current.get(fid)
        if before is not None:
            if versions.get(fid) != change['version'] or change['before'] != before:
                raise FileExistsError('拓扑底图已变化')
        elif change['before'] is not None or change['version'] != 0:
            raise ValueError('新增要素无效')
        after = change['after']
        if after is not None and (not isinstance(after, dict) or after.get('type') != 'Feature' or not isinstance(after.get('properties'), dict) or str(after['properties'].get('featureId')) != fid):
            raise ValueError('变更要素无效')
    if any(not isinstance(k, str) or not isinstance(v, list) or any(not isinstance(x, str) for x in v) for k, v in neighbors.items()):
        raise ValueError('邻接结果无效')
    missing = _missing_features(scope, current)
    baseline_neighbors = _base_neighbors(features) if missing else None
    with closing(_connect()) as db:
        db.execute('BEGIN IMMEDIATE')
        fresh_base = catalog.load_features(*scope)
        if _digest(fresh_base) != _digest(base):
            raise FileExistsError('拓扑底图已变化')
        _check_base(db, scope, fresh_base, bind=True)
        _versions(db, scope, changes)
        present = {row[0] for row in db.execute('SELECT feature_id FROM local_topology_features WHERE year=? AND level=? AND province=?', scope)}
        missing_now = set(current) - present
        if missing_now:
            if baseline_neighbors is None or not missing_now <= missing:
                raise FileExistsError('拓扑底库已变化，请重试')
            for fid, feature in current.items():
                row = db.execute('SELECT version FROM local_topology_features WHERE year=? AND level=? AND province=? AND feature_id=?', (*scope, fid)).fetchone()
                if (row[0] if row else 0) != feature['properties']['version']:
                    raise FileExistsError('拓扑底库已变化，请重试')
            for fid in missing_now:
                feature = current[fid]
                db.execute('INSERT INTO local_topology_features VALUES(?,?,?,?,?,?,?)', (*scope, fid, _json(feature), feature['properties']['version'], _json(baseline_neighbors[fid])))
        old = {}
        for fid in neighbors:
            row = db.execute('SELECT neighbors FROM local_topology_features WHERE year=? AND level=? AND province=? AND feature_id=?', (*scope, fid)).fetchone()
            old[fid] = json.loads(row[0]) if row else []
        cursor = db.execute('INSERT INTO local_topology_proposals(author,year,level,province,reason,source,status,changes,neighbors,old_neighbors,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)', (author, *scope, data['reason'].strip(), data['source'].strip(), 'pending', _json(changes), _json(neighbors), _json(old), proposals._utc_now()))
        db.commit()
        return {'id': cursor.lastrowid, 'status': 'pending'}


def _review(data, actor):
    if set(data) != {'id', 'decision', 'reason'} or type(data['id']) is not int or data['decision'] not in ('accept', 'reject', 'revert') or not isinstance(data['reason'], str) or len(data['reason']) > 1000:
        raise ValueError('审核请求无效')
    if data['decision'] == 'reject' and not data['reason'].strip():
        raise ValueError('驳回原因不能为空')
    with closing(_connect()) as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT * FROM local_topology_proposals WHERE id=?', (data['id'],)).fetchone()
        if row is None:
            raise ValueError('提案不存在')
        if row['author'] == actor:
            raise PermissionError('不能审核自己的提案')
        decision = data['decision']
        if (decision in ('accept', 'reject') and row['status'] != 'pending') or (decision == 'revert' and row['status'] not in ('accepted', 'rejected')):
            raise FileExistsError('提案状态冲突')
        scope = (row['year'], row['level'], row['province'])
        changes = json.loads(row['changes'])
        if decision == 'accept' or (decision == 'revert' and row['status'] == 'accepted'):
            if scope[1] == 'province' and scope[2] != 'all':
                raise FileExistsError('旧版省级范围不能安全采纳或撤回')
            _check_base(db, scope, catalog.load_features(*scope))
            undo = decision == 'revert'
            _versions(db, scope, changes, 1 if undo else 0)
            adj = json.loads(row['old_neighbors'] if undo else row['neighbors'])
            for change in changes:
                fid = change['id']
                feature = change['before'] if undo else change['after']
                db.execute('INSERT INTO local_topology_features VALUES(?,?,?,?,?,?,?) ON CONFLICT(year,level,province,feature_id) DO UPDATE SET feature=excluded.feature,version=excluded.version,neighbors=excluded.neighbors', (*scope, fid, _json(feature) if feature is not None else None, change['version'] + (2 if undo else 1), _json(adj.get(fid, []))))
            for fid, neighbors in adj.items():
                if fid not in {c['id'] for c in changes}:
                    db.execute('UPDATE local_topology_features SET neighbors=? WHERE year=? AND level=? AND province=? AND feature_id=?', (_json(neighbors), *scope, fid))
        status = {'accept': 'accepted', 'reject': 'rejected', 'revert': 'reverted'}[decision]
        db.execute('UPDATE local_topology_proposals SET status=? WHERE id=?', (status, data['id']))
        db.execute('INSERT INTO local_topology_events(proposal_id,actor,decision,reason,created_at) VALUES(?,?,?,?,?)', (data['id'], actor, decision, data['reason'], proposals._utc_now()))
        db.commit()
        return {'id': data['id'], 'status': status}


def handle(handler, path, query):
    path = path.rstrip('/')
    if path not in ('/api/topology', '/api/topology/reviews'):
        return False
    try:
        denied = review._check_local(handler) or review._check_csrf(handler)
        if denied:
            _send(handler, 403, {'error': denied})
            return True
        method = getattr(handler, 'command', 'GET')
        if path.endswith('/reviews'):
            status, error = review._verify_token(handler.headers)
            if error:
                _send(handler, status, {'error': error})
                return True
        actor, cookie = _session(handler)
        if method == 'GET' and path == '/api/topology':
            scope = _scope({k: catalog._q(query, k) for k in ('year', 'level', 'province')})
            features = overlay_features(*scope, catalog.load_features(*scope))
            _send(handler, 200, {'type': 'FeatureCollection', 'features': features}, cookie)
        elif method == 'GET':
            status = catalog._q(query, 'status')
            if status not in ('pending', 'accepted'):
                raise ValueError('status 无效')
            with closing(_connect()) as db:
                rows = db.execute('SELECT * FROM local_topology_proposals WHERE status=? ORDER BY id DESC', (status,)).fetchall()
                items = [{k: row[k] for k in ('id', 'year', 'level', 'province', 'reason', 'source', 'status')} | {'changes': json.loads(row['changes'])} for row in rows]
            _send(handler, 200, {'items': items}, cookie)
        elif method == 'POST':
            data = proposals._read_json_body(handler, handler.headers)
            if data is None:
                return True
            result = _review(data, actor) if path.endswith('/reviews') else _submit(handler, data, actor)
            _send(handler, 200 if path.endswith('/reviews') else 201, result, cookie)
        else:
            _send(handler, 405, {'error': '不支持的请求方法'}, cookie)
    except PermissionError as exc:
        _send(handler, 403, {'error': str(exc)})
    except FileExistsError as exc:
        _send(handler, 409, {'error': str(exc)})
    except (ValueError, KeyError, TypeError) as exc:
        _send(handler, 400, {'error': str(exc)})
    except (OSError, sqlite3.Error, RuntimeError):
        _send(handler, 503, {'error': '拓扑服务暂不可用'})
    return True
