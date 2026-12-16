#!/usr/bin/env python3
"""Inspect or transfer one pre-existing polygon between administrative rows.

Requires Shapely 2. All paths, years and row identifiers are supplied by the
operator. inspect is read-only; apply requires an explicit authorization flag,
per-layer component hashes, and absent output files (it never overwrites them). Coordinates use
the source CRS; no reprojection, clipping, or boundary editing is performed.
"""
import argparse
import base64
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import struct
import sys
import tempfile
from urllib.parse import quote

import shapely
from shapely.geometry import Point, MultiPolygon


def fail(message):
    raise ValueError(message)


def ident(value):
    if not re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]*', value):
        fail('Unsafe identifier: ' + value)
    return '"' + value + '"'


def digest(data):
    return hashlib.sha256(data).hexdigest()


def file_hash(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def connect_ro(path):
    return sqlite3.connect('file:' + quote(path.resolve().as_posix(), safe='/:') + '?mode=ro', uri=True)


def decode(blob):
    if not blob or len(blob) < 8 or blob[:2] != b'GP' or blob[2] != 0:
        fail('Invalid or unsupported GeoPackage geometry header')
    flags = blob[3]
    env = (flags >> 1) & 7
    sizes = {0: 0, 1: 32, 2: 48, 3: 48, 4: 64}
    if env not in sizes or flags & 0xe0 or flags & 0x10:
        fail('Unsupported geometry flags or empty geometry')
    offset = 8 + sizes[env]
    endian = '<' if flags & 1 else '>'
    srs = struct.unpack(endian + 'i', blob[4:8])[0]
    geometry = shapely.from_wkb(blob[offset:])
    if geometry.geom_type != 'MultiPolygon' or geometry.is_empty or geometry.has_z:
        fail('Expected nonempty 2D MultiPolygon')
    if env:
        stored = struct.unpack(endian + '4d', blob[8:40])
        x0, y0, x1, y1 = geometry.bounds
        if stored != (x0, x1, y0, y1):
            fail('Existing GeoPackage envelope does not match geometry')
    return geometry, srs, flags


def encode(geometry, srs, flags):
    # Preserve the original envelope indicator and byte order, updating all bounds.
    env = (flags >> 1) & 7
    if env not in (0, 1):
        fail('Only 2D envelopes supported for modifications')
    endian = '<' if flags & 1 else '>'
    x0, y0, x1, y1 = geometry.bounds
    header = b'GP' + bytes((0, flags)) + struct.pack(endian + 'i', srs)
    if env:
        header += struct.pack(endian + '4d', x0, x1, y0, y1)
    return header + shapely.to_wkb(geometry, byte_order=1 if flags & 1 else 0, output_dimension=2)


def layers(con, year):
    result = {}
    for level in ('province', 'prefecture', 'county'):
        table = f'T{year}_{level}'
        rows = con.execute('SELECT column_name,geometry_type_name,srs_id,z,m FROM gpkg_geometry_columns WHERE table_name=?', (table,)).fetchall()
        if len(rows) != 1 or rows[0][1:] != ('MULTIPOLYGON', 4326, 0, 0):
            fail(f'{table}: expected one 2D EPSG:4326 MULTIPOLYGON column')
        col = rows[0][0]
        columns = con.execute(f'PRAGMA table_info({ident(table)})').fetchall()
        pk = [r[1] for r in columns if r[5]]
        if pk != ['fid'] or col != 'geom':
            fail(f'{table}: unsupported primary key or geometry column')
        result[level] = table
    return result


def read_row(con, table, fid):
    row = con.execute(f'SELECT * FROM {ident(table)} WHERE fid=?', (fid,)).fetchone()
    if row is None:
        fail(f'{table}: missing fid {fid}')
    names = [r[1] for r in con.execute(f'PRAGMA table_info({ident(table)})')]
    record = dict(zip(names, row))
    geom, srs, flags = decode(record['geom'])
    if srs != 4326 or not geom.is_valid:
        fail(f'{table} fid {fid}: invalid geometry or unexpected SRS')
    return record, geom, flags


def component_hash(part):
    # Canonicalized hash permits comparing ring ordering across levels.
    return digest(shapely.to_wkb(shapely.normalize(part), byte_order=1, output_dimension=2))


def inspect(con, tables, x, y, radius):
    point = Point(x, y)
    for level, table in tables.items():
        for fid, blob in con.execute(f'SELECT fid,geom FROM {ident(table)}'):
            if blob is None:
                continue
            geom, _, _ = decode(blob)
            for index, part in enumerate(geom.geoms):
                if part.distance(point) <= radius:
                    row = con.execute(f'SELECT * FROM {ident(table)} WHERE fid=?', (fid,)).fetchone()
                    names = [r[1] for r in con.execute(f'PRAGMA table_info({ident(table)})')]
                    attrs = {k: v for k, v in zip(names, row) if k in ('fid', '省', '地名', '区划码', '县级', '地级', '省级')}
                    print(json.dumps({'level': level, 'attributes': attrs, 'component_index': index, 'sha256': component_hash(part), 'bounds': part.bounds, 'area_degrees_squared': part.area, 'distance_degrees': part.distance(point), 'valid': part.is_valid}, ensure_ascii=False))


def snapshot(con, table, excluded):
    # Hash every column with unambiguous SQLite value encoding, including geometry bytes.
    h = hashlib.sha256()
    count = 0
    for row in con.execute(f'SELECT * FROM {ident(table)} ORDER BY fid'):
        if row[0] in excluded:
            continue
        for value in row:
            if value is None:
                data, kind = b'', b'n'
            elif isinstance(value, bytes):
                data, kind = value, b'b'
            elif isinstance(value, str):
                data, kind = value.encode('utf-8'), b's'
            elif isinstance(value, int):
                data, kind = str(value).encode(), b'i'
            elif isinstance(value, float):
                data, kind = struct.pack('>d', value), b'f'
            else:
                fail('Unsupported SQLite value')
            h.update(kind + struct.pack('>Q', len(data)) + data)
        count += 1
    return count, h.hexdigest()


def index_name(con, table):
    name = f'rtree_{table}_geom'
    exists = con.execute('SELECT 1 FROM sqlite_master WHERE type="table" AND name=?', (name,)).fetchone()
    try:
        registered = con.execute('SELECT 1 FROM gpkg_extensions WHERE table_name=? AND column_name=? AND extension_name=?', (table, 'geom', 'gpkg_rtree_index')).fetchone()
    except sqlite3.OperationalError:
        registered = None
    if bool(exists) != bool(registered):
        fail(f'{table}: inconsistent RTree registration')
    # Triggers may call unavailable spatial functions or change other data.
    triggers = con.execute('SELECT name FROM sqlite_master WHERE type="trigger" AND tbl_name=?', (table,)).fetchall()
    if triggers:
        fail(f'{table}: triggers require an external spatial SQLite implementation; refusing to modify')
    return name if exists else None


def check_index(con, table, index):
    if not index:
        return
    # SQLite RTree expands float32 bounds outward. Require enclosure and a small
    # float32 rounding allowance, detecting missing, stale, and extra entries.
    entries = {r[0]: r[1:] for r in con.execute(f'SELECT id,minx,maxx,miny,maxy FROM {ident(index)}')}
    count = 0
    for fid, blob in con.execute(f'SELECT fid,geom FROM {ident(table)} WHERE geom IS NOT NULL'):
        geom, _, _ = decode(blob)
        x0, y0, x1, y1 = geom.bounds
        if fid not in entries:
            fail(f'{index}: missing entry {fid}')
        a, b, c, d = entries.pop(fid)
        tolerance = max(1.0, abs(x0), abs(x1), abs(y0), abs(y1)) * 2e-6
        if not (a <= x0 <= b and a <= x1 <= b and c <= y0 <= d and c <= y1 <= d and abs(a-x0) <= tolerance and abs(b-x1) <= tolerance and abs(c-y0) <= tolerance and abs(d-y1) <= tolerance):
            fail(f'{index}: incorrect envelope for {fid}')
        count += 1
    if entries:
        fail(f'{index}: extra entries')
    return count


def apply(source, output, year, args):
    if not args.authorized:
        fail('apply requires --authorized after explicit approval')
    if not re.fullmatch(r'[A-Za-z0-9_-]+', args.output_stem):
        fail('Output stem must contain only letters, digits, underscore or hyphen')
    if output.exists() and not output.is_dir():
        fail('Output path must be a directory')
    if source.resolve().is_relative_to(output.resolve()) or output.resolve().is_relative_to(source.resolve()):
        fail('Source and output paths must be separate')
    for suffix in ('-wal', '-journal'):
        if Path(str(source) + suffix).exists():
            fail('Source has an SQLite journal/WAL; refuse raw copy')
    before_hash = file_hash(source)
    with connect_ro(source) as original:
        tables = layers(original, year)
        if original.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
            fail('Source SQLite integrity check failed')
        plans = {}
        selected = []
        for level in ('prefecture', 'county'):
            table = tables[level]
            src_id = getattr(args, level + '_source')
            dst_id = getattr(args, level + '_target')
            expected = getattr(args, level + '_component')
            if src_id == dst_id:
                fail(f'{level}: source and target must differ')
            src, sg, sf = read_row(original, table, src_id)
            dst, dg, df = read_row(original, table, dst_id)
            if src.get('地级') != '珠海市' or dst.get('地级') != '深圳市':
                fail(f'{level}: expected 珠海市 source and 深圳市 target')
            if src.get('区划码') != getattr(args, level + '_source_code') or dst.get('区划码') != getattr(args, level + '_target_code'):
                fail(f'{level}: source or target administrative code mismatch')
            matches = [i for i, part in enumerate(sg.geoms) if component_hash(part) == expected]
            if len(matches) != 1:
                fail(f'{level}: component hash must identify exactly one source polygon')
            index = matches[0]
            part = sg.geoms[index]
            if len(sg.geoms) < 2 or any(part.intersects(p) for p in dg.geoms):
                fail(f'{level}: removal would empty source or target intersects island')
            new_src = MultiPolygon([p for i, p in enumerate(sg.geoms) if i != index])
            new_dst = MultiPolygon(list(dg.geoms) + [part])
            if not new_src.is_valid or not new_dst.is_valid:
                fail(f'{level}: resulting geometry invalid')
            if not shapely.union(sg, dg).equals(shapely.union(new_src, new_dst)):
                fail(f'{level}: layer union changed')
            if abs((sg.area + dg.area) - (new_src.area + new_dst.area)) > max(1e-14, (sg.area + dg.area) * 1e-12):
                fail(f'{level}: combined area changed')
            idx = index_name(original, table)
            check_index(original, table, idx)
            plans[level] = (table, src_id, dst_id, src, dst, sg, dg, new_src, new_dst, sf, df, idx)
            selected.append(part)
        if not selected[0].equals_exact(selected[1], 0, normalize=True):
            fail('Selected prefecture and county components do not have identical coordinates')
        province = tables['province']
        matches = []
        for fid, blob in original.execute(f'SELECT fid,geom FROM {ident(province)} WHERE geom IS NOT NULL'):
            geom, _, _ = decode(blob)
            for part in geom.geoms:
                if part.equals_exact(selected[0], 0, normalize=True):
                    matches.append(fid)
        if len(matches) != 1:
            fail('Selected island must match exactly one province component')
        index_name(original, province)
        check_index(original, province, index_name(original, province))
        snapshots = {level: snapshot(original, table, {plans[level][1], plans[level][2]} if level in plans else set()) for level, table in tables.items()}
        if file_hash(source) != before_hash:
            fail('Source changed during inspection')
        output.mkdir(parents=True, exist_ok=True)
        dest = output / (args.output_stem + '.gpkg')
        receipt_path = output / (args.output_stem + '.json')
        if dest.exists() or receipt_path.exists():
            fail('Output already exists')
        fd, tmpname = tempfile.mkstemp(prefix='.neilingding_', suffix='.gpkg', dir=output)
        os.close(fd)
        temp = Path(tmpname)
        try:
            shutil.copyfile(source, temp)
            if file_hash(temp) != before_hash:
                fail('Copied source hash differs')
            receipt = {'source': str(source.resolve()), 'year': year, 'source_sha256': before_hash, 'province_fid': matches[0], 'island_sha256': component_hash(selected[0]), 'island_bounds': selected[0].bounds, 'island_area_degrees_squared': selected[0].area, 'changes': []}
            with closing(sqlite3.connect(temp)) as edited, edited:
                edited.execute('BEGIN IMMEDIATE')
                for level, plan in plans.items():
                    table, src_id, dst_id, src, dst, sg, dg, ns, nd, sf, df, idx = plan
                    for fid, old, geometry, flags in ((src_id, src, ns, sf), (dst_id, dst, nd, df)):
                        blob = encode(geometry, 4326, flags)
                        edited.execute(f'UPDATE {ident(table)} SET geom=? WHERE fid=?', (blob, fid))
                        if idx:
                            x0, y0, x1, y1 = geometry.bounds
                            edited.execute(f'UPDATE {ident(idx)} SET minx=?,maxx=?,miny=?,maxy=? WHERE id=?', (x0, x1, y0, y1, fid))
                        actual, actual_geom, _ = read_row(edited, table, fid)
                        if any(actual[k] != old[k] for k in old if k != 'geom') or not actual_geom.equals_exact(geometry, 0):
                            fail(f'{table} fid {fid}: attributes or geometry failed verification')
                        receipt['changes'].append({'layer': table, 'fid': fid, 'original_geometry_base64': base64.b64encode(old['geom']).decode('ascii'), 'original_geometry_sha256': digest(old['geom']), 'new_geometry_sha256': digest(blob)})
                    check_index(edited, table, idx)
                for level, table in tables.items():
                    excluded = {plans[level][1], plans[level][2]} if level in plans else set()
                    if snapshot(edited, table, excluded) != snapshots[level]:
                        fail(f'{table}: unrelated row changed')
                if edited.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                    fail('Output SQLite integrity check failed')
            if file_hash(source) != before_hash:
                fail('Source changed during processing')
            receipt['output_sha256'] = file_hash(temp)
            receipt['verification'] = {'unaffected_rows_identical': True, 'affected_attributes_identical': True, 'unselected_components_unchanged': True, 'three_layer_unions_unchanged': True, 'geometry_valid': True, 'rtree_envelopes_checked_if_present': True, 'sqlite_integrity': 'ok'}
            # Write receipt before publishing the result; remove both on failure.
            with receipt_path.open('x', encoding='utf-8') as f:
                json.dump(receipt, f, ensure_ascii=False, indent=2)
                f.write('\n')
            os.replace(temp, dest)
            print(json.dumps({'output': str(dest), 'receipt': str(receipt_path), 'sha256': receipt['output_sha256']}, ensure_ascii=False))
        except Exception:
            temp.unlink(missing_ok=True)
            receipt_path.unlink(missing_ok=True)
            raise


def ordered_rows(con, table):
    info = sorted(con.execute(f'PRAGMA table_info({ident(table)})'), key=lambda r: r[5])
    keys = [r[1] for r in info if r[5]]
    order = ','.join(ident(c) for c in keys) if keys else 'rowid'
    return con.execute(f'SELECT * FROM {ident(table)} ORDER BY {order}')


def verify_year(source, dest, receipt_path, year, island):
    rec = json.loads(receipt_path.read_text(encoding='utf-8'))
    if rec.get('year') != year or len(rec.get('changes', [])) != 4:
        fail(f'T{year}: receipt year or change count')
    if file_hash(source) != rec['source_sha256'] or file_hash(dest) != rec['output_sha256']:
        fail(f'T{year}: file hash mismatch')
    if not all(v is True or v == 'ok' for v in rec['verification'].values()):
        fail(f'T{year}: verification flag is not true')
    changes = {(c['layer'], c['fid']): c for c in rec['changes']}
    if len(changes) != 4:
        fail(f'T{year}: duplicate changed records')
    roles = {}
    with connect_ro(source) as sc, connect_ro(dest) as dc:
        if dc.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
            fail(f'T{year}: SQLite integrity')
        tables = layers(sc, year)
        if layers(dc, year) != tables:
            fail(f'T{year}: layer definitions differ')
        listed_s = [r[0] for r in sc.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        listed_d = [r[0] for r in dc.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        if listed_s != listed_d:
            fail(f'T{year}: table list differs')
        for table in listed_s:
            if table in tables.values():
                continue
            for a, b in zip(ordered_rows(sc, table), ordered_rows(dc, table), strict=True):
                if a != b:
                    fail(f'T{year} {table}: non-layer record changed')
        for level, table in tables.items():
            snames = [r[1] for r in sc.execute(f'PRAGMA table_info({ident(table)})')]
            dnames = [r[1] for r in dc.execute(f'PRAGMA table_info({ident(table)})')]
            if snames != dnames or snames[:2] != ['fid', 'geom']:
                fail(f'T{year} {table}: schema mismatch')
            old, new = {}, {}
            changed_count = 0
            srows, drows = ordered_rows(sc, table), ordered_rows(dc, table)
            while True:
                rs, rd = srows.fetchone(), drows.fetchone()
                if rs is None or rd is None:
                    if rs is not None or rd is not None:
                        fail(f'T{year} {table}: row count differs')
                    break
                if rs[0] != rd[0]:
                    fail(f'T{year} {table}: fid differs')
                key = (table, rs[0])
                if key not in changes:
                    if rs != rd:
                        fail(f'{key}: unrelated record or geometry bytes changed')
                    continue
                changed_count += 1
                c = changes[key]
                if base64.b64decode(c['original_geometry_base64']) != rs[1]:
                    fail(f'{key}: receipt preimage differs from source')
                if digest(rd[1]) != c['new_geometry_sha256']:
                    fail(f'{key}: output geometry differs from receipt')
                if rs[:1] + rs[2:] != rd[:1] + rd[2:]:
                    fail(f'{key}: non-geometry attribute changed')
                a, b = decode(rs[1])[0], decode(rd[1])[0]
                if not a.is_valid or not b.is_valid:
                    fail(f'{key}: invalid geometry')
                old[rs[0]], new[rs[0]] = a, b
                bh = [component_hash(p) for p in a.geoms]
                ah = [component_hash(p) for p in b.geoms]
                was, now = bh.count(island), ah.count(island)
                attrs = dict(zip(dnames, rd))
                if was == 1 and now == 0:
                    pos = bh.index(island)
                    if bh[:pos] + bh[pos + 1:] != ah or len(a.geoms) != len(b.geoms) + 1 or not b.geoms:
                        fail(f'{key}: source changed beyond removing the island')
                    if not all(b.geoms[j].equals_exact(a.geoms[j if j < pos else j + 1], 0) for j in range(len(b.geoms))):
                        fail(f'{key}: another source component was edited')
                    roles[level + '_source'] = rs[0]
                    if level in ('prefecture', 'county'):
                        want = ('440400', '珠海市') if level == 'prefecture' else ('440402', '香洲区')
                        if (attrs.get('区划码'), attrs.get('地名')) != want or (level == 'county' and attrs.get('地级') != '珠海市'):
                            fail(f'{key}: wrong source identity')
                elif was == 0 and now == 1:
                    if bh + [island] != ah or len(b.geoms) != len(a.geoms) + 1:
                        fail(f'{key}: target changed beyond adding the island')
                    if not all(b.geoms[j].equals_exact(a.geoms[j], 0) for j in range(len(a.geoms))):
                        fail(f'{key}: another target component was edited')
                    if component_hash(b.geoms[-1]) != island:
                        fail(f'{key}: island fingerprint differs')
                    roles[level + '_target'] = rs[0]
                    roles[level + '_island'] = b.geoms[-1]
                    if level in ('prefecture', 'county'):
                        want = ('440300', '深圳市') if level == 'prefecture' else ('440305', '南山区')
                        if (attrs.get('区划码'), attrs.get('地名'), attrs.get('省级')) != (want[0], want[1], '广东省'):
                            fail(f'{key}: wrong destination identity')
                        if level == 'county' and attrs.get('地级') != '深圳市':
                            fail(f'{key}: wrong destination prefecture')
                else:
                    fail(f'{key}: unexpected island component counts {was}->{now}')
            if changed_count != (0 if level == 'province' else 2):
                fail(f'T{year} {table}: unexpected changed row count')
            index = index_name(dc, table)
            check_index(dc, table, index)
            if level in ('prefecture', 'county'):
                sf, tf = roles.get(level + '_source'), roles.get(level + '_target')
                if sf is None or tf is None or (level + '_island') not in roles:
                    fail(f'T{year} {level}: missing source or target role')
                u0, u1 = shapely.union(old[sf], old[tf]), shapely.union(new[sf], new[tf])
                if not (u0.is_valid and u1.is_valid and u0.equals(u1)):
                    fail(f'T{year} {level}: affected geometry union changed')
                a0, a1 = sum(g.area for g in old.values()), sum(g.area for g in new.values())
                if abs(a0 - a1) > max(1e-13, a0 * 1e-11):
                    fail(f'T{year} {level}: affected combined area changed')
        if 'prefecture_island' not in roles or 'county_island' not in roles or not roles['prefecture_island'].equals_exact(roles['county_island'], 0, normalize=True):
            fail(f'T{year}: city/county island outlines differ')
        pid = rec.get('province_fid')
        ps = sc.execute(f'SELECT * FROM {ident(tables["province"])} WHERE fid=?', (pid,)).fetchone()
        pd = dc.execute(f'SELECT * FROM {ident(tables["province"])} WHERE fid=?', (pid,)).fetchone()
        if ps is None or ps != pd or [component_hash(p) for p in decode(ps[1])[0].geoms].count(island) != 1:
            fail(f'T{year}: province membership or island count')
    return roles, rec['output_sha256']


def verify_range(source_dir, output_dir, first, last, island):
    if first > last or not output_dir.is_dir():
        fail('Invalid verification range or output directory')
    expected = {name for y in range(first, last + 1) for name in (f'T{y}_NLD.gpkg', f'T{y}_NLD.json')}
    actual = {p.name for p in output_dir.iterdir() if p.is_file()}
    if actual != expected:
        fail(f'Output files differ from range: {sorted(actual ^ expected)}')
    for year in range(first, last + 1):
        roles, sha = verify_year(source_dir / f'T{year}.gpkg', output_dir / f'T{year}_NLD.gpkg', output_dir / f'T{year}_NLD.json', year, island)
        print(f'{year} OK pref {roles["prefecture_source"]}->{roles["prefecture_target"]} county {roles["county_source"]}->{roles["county_target"]} sha256={sha}')
    print(f'VERIFIED {last - first + 1} years ({first}-{last})')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    inspect_parser = sub.add_parser('inspect', help='Read-only component discovery')
    inspect_parser.add_argument('--source', type=Path, required=True)
    inspect_parser.add_argument('--year', type=int, required=True)
    inspect_parser.add_argument('--x', type=float, required=True)
    inspect_parser.add_argument('--y', type=float, required=True)
    inspect_parser.add_argument('--radius', type=float, default=0.025)
    run = sub.add_parser('apply', help='Create a verified corrected copy for one explicitly approved year')
    run.add_argument('--source', type=Path, required=True)
    run.add_argument('--output-dir', type=Path, required=True)
    run.add_argument('--year', type=int, required=True)
    run.add_argument('--output-stem', required=True, help='Output filename stem, without extension')
    for level in ('prefecture', 'county'):
        run.add_argument('--' + level + '-source', type=int, required=True)
        run.add_argument('--' + level + '-target', type=int, required=True)
        run.add_argument('--' + level + '-source-code', required=True)
        run.add_argument('--' + level + '-target-code', required=True)
        run.add_argument('--' + level + '-component', required=True, help='SHA-256 reported by inspect')
    run.add_argument('--authorized', action='store_true')
    verify = sub.add_parser('verify', help='Read-only independent verification of generated copies')
    verify.add_argument('--source-dir', type=Path, required=True)
    verify.add_argument('--output-dir', type=Path, required=True)
    verify.add_argument('--from-year', type=int, required=True)
    verify.add_argument('--to-year', type=int, required=True)
    verify.add_argument('--island-sha256', required=True, help='Expected canonical component SHA-256')
    args = parser.parse_args()
    try:
        if args.command == 'inspect':
            if not args.source.is_file():
                fail('Source file does not exist')
            if args.radius < 0:
                fail('Radius must be nonnegative')
            with connect_ro(args.source) as con:
                inspect(con, layers(con, args.year), args.x, args.y, args.radius)
        elif args.command == 'apply':
            if not args.source.is_file():
                fail('Source file does not exist')
            apply(args.source, args.output_dir, args.year, args)
        else:
            verify_range(args.source_dir, args.output_dir, args.from_year, args.to_year, args.island_sha256)
    except (ValueError, OSError, sqlite3.Error) as exc:
        print('ERROR: ' + str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
