#!/usr/bin/env python3
"""Build descriptive adjacent-year snapshot differences, never administrative events.

Match within (level, provinceCode): unique nonempty code first; duplicate codes
only when the name uniquely identifies a record on both sides; then unique
nonempty name for remaining records. Ambiguous records remain unmatched.
The first year is a baseline and has no comparisons.

Geometry comparison uses WGS84 longitude/latitude planar coordinates. Exact
coordinate equality is a fast path. Otherwise Shapely repairs invalid polygons,
simplifies each with topology preserved at 0.00005 degrees, and compares the
symmetric-difference area. A difference is material only if it exceeds BOTH
0.000001 square degrees and 0.1% of the larger simplified area. This handles
ring rotation/order and small simplification noise; it is an approximation,
not a metric-area measurement or evidence of an administrative change.
Requires Shapely 2. Single process, sequential years.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import tempfile
from collections import Counter, defaultdict
from pathlib import Path

from shapely import make_valid
from shapely.geometry import shape

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ('CTAmap 年度快照对照（非行政事件；同层级同省代码优先唯一编码、同名消歧，'
          '再按唯一名称匹配；几何以经纬度平面拓扑保留简化0.00005度后，'
          '对称差面积同时超过0.000001平方度及较大面积的0.1%为实质变化）')


def read(path):
    with path.open(encoding='utf-8-sig') as stream:
        return json.load(stream)


def load_year(root, year):
    directory = root / str(year)
    records = read(directory / 'search.json')['results']
    geometries = {}
    for path in sorted((directory / 'features').glob('*/*.json')):
        for feature in read(path)['features']:
            p = feature['properties']
            key = (str(p['level']), str(p['provinceCode']), str(p['featureId']))
            if key in geometries:
                raise ValueError(f'duplicate geometry key {year} {key}')
            geometries[key] = feature['geometry']
    seen = set()
    for record in records:
        if record.get('year') != year:
            raise ValueError(f'wrong search year: {record}')
        key = (str(record['level']), str(record['provinceCode']), str(record['featureId']))
        if key in seen or key not in geometries:
            raise ValueError(f'duplicate or missing search geometry {year} {key}')
        if not re.fullmatch(r'\d{6}', key[1]) or not key[2]:
            raise ValueError(f'unlocatable search record {year} {key}')
        seen.add(key)
    return records, geometries


def match(before, after):
    left, right = set(range(len(before))), set(range(len(after)))
    pairs = []

    def pass_match(field, extra=None):
        groups = []
        for indices, records in ((left, before), (right, after)):
            d = defaultdict(list)
            for i in indices:
                r = records[i]
                value = str(r.get(field) or '').strip()
                if value:
                    key = (str(r['level']), str(r['provinceCode']), value)
                    if extra:
                        key += (str(r.get(extra) or '').strip(),)
                    d[key].append(i)
            groups.append(d)
        for key in sorted(groups[0].keys() & groups[1].keys()):
            a, b = groups[0][key], groups[1][key]
            if len(a) == len(b) == 1 and (not extra or key[-1]):
                i, j = a[0], b[0]
                left.remove(i); right.remove(j); pairs.append((i, j))

    pass_match('code')
    pass_match('code', 'name')
    pass_match('name')
    return pairs, sorted(left), sorted(right)


def geometry_changed(a, b):
    if a == b:
        return False
    if a is None or b is None:
        raise ValueError('missing geometry in matched pair')
    def prepared(obj):
        g = shape(obj)
        if not g.is_valid:
            g = make_valid(g)
        return g.simplify(0.00005, preserve_topology=True)
    x, y = prepared(a), prepared(b)
    if x.equals(y):
        return False
    area = x.symmetric_difference(y).area
    return area > 0.000001 and area > 0.001 * max(x.area, y.area)


def geom_key(r):
    return (str(r['level']), str(r['provinceCode']), str(r['featureId']))


def event(year, kind, before, after):
    r = after or before
    labels = {'added': '快照新增', 'removed': '快照消失', 'name': '名称差异',
              'code': '编码差异', 'geometry': '边界几何差异'}
    identity = json.dumps([year, kind, geom_key(before) if before else None,
                           geom_key(after) if after else None], ensure_ascii=False, separators=(',', ':'))
    return {'id': 'diff-' + hashlib.sha256(identity.encode('utf-8')).hexdigest()[:24],
            'year': year, 'title': f"{r['name']}：{labels[kind]}", 'type': kind,
            'province': r.get('provinceName') or '', 'name': r.get('name') or '',
            'code': r.get('code') or '', 'level': r['level'], 'source': SOURCE,
            'beforeName': before.get('name') if before else None,
            'beforeCode': before.get('code') if before else None,
            'afterName': after.get('name') if after else None,
            'afterCode': after.get('code') if after else None,
            'before': before, 'after': after}


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=path.name + '.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as stream:
            json.dump(value, stream, ensure_ascii=False, separators=(',', ':'))
            stream.write('\n')
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--packages', type=Path, default=ROOT / 'runtime/cloud-release/packages')
    parser.add_argument('--output', type=Path, default=ROOT / 'public/changes/diffs')
    args = parser.parse_args()
    years = sorted(int(p.name) for p in args.packages.iterdir() if p.is_dir() and re.fullmatch(r'\d{4}', p.name))
    if not years or years != list(range(years[0], years[-1] + 1)):
        raise ValueError('year packages must be nonempty and consecutive')
    previous, previous_geometries = load_year(args.packages, years[0])
    write_json(args.output / f'{years[0]}.json', [])
    counts = Counter()
    print(f'{years[0]}: baseline', flush=True)
    for year in years[1:]:
        current, current_geometries = load_year(args.packages, year)
        pairs, removed, added = match(previous, current)
        events = [event(year, 'removed', previous[i], None) for i in removed]
        events += [event(year, 'added', None, current[j]) for j in added]
        for i, j in pairs:
            a, b = previous[i], current[j]
            if a.get('name') != b.get('name'):
                events.append(event(year, 'name', a, b))
            if a.get('code') != b.get('code'):
                events.append(event(year, 'code', a, b))
            if geometry_changed(previous_geometries[geom_key(a)], current_geometries[geom_key(b)]):
                events.append(event(year, 'geometry', a, b))
        events.sort(key=lambda e: (e['level'], e['province'], e['name'], e['code'], e['type'], e['id']))
        write_json(args.output / f'{year}.json', events)
        counts.update(e['type'] for e in events)
        print(f'{year}: {len(events)} differences, {len(pairs)} matched', flush=True)
        previous, previous_geometries = current, current_geometries
    print('totals:', dict(counts), flush=True)


if __name__ == '__main__':
    main()
