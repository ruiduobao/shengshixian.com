#!/usr/bin/env python3
"""Annual GPKG → SHP/KML/GeoJSON ZIP converter shared by local and public sources.

Contract:
  build_archive(source: Path, year: int, fmt: str, target: Path) -> None
  fmt is one of 'shp' | 'kml' | 'geojson'; target is the output ZIP path and is
  written atomically. Errors are raised; nothing critical is printed to stdout.

Output contract (verified against qa/check_annual_formats.py):
- One ZIP with exactly three independent datasets, one per level:
  CTAmap_<year>_{province|prefecture|county}.<shp|kml|geojson> (SHP ZIPs also
  carry the .shx/.dbf/.prj/.cpg companions per dataset).
- Only the eight public fields featureId, code, name, level, provinceCode,
  provinceName, year, kind are exported (SHP abbreviates provinceCode ->
  provinceCd and provinceName -> provinceNm for the 10-byte DBF limit).
  Internal columns (fid, DOC_REF, notes, lineage keys, ...) never leave the
  source file.
- Geometry is WGS84 (EPSG:4326), 2D; text is UTF-8 (SHP declares UTF-8 via
  .cpg). Missing codes ("缺码") are preserved as empty values, never filled in.
- Features without geometry keep their attributes with an empty geometry, and
  a plain-text missing-geometry list is appended to the ZIP so nothing is
  lost silently (public downloads contain no such features).

Sources: public-simplified downloads (fields already public) and local
research GPKGs (R1/R2/NLD, Chinese columns) via an explicit field mapping;
local features without a public featureId get a deterministic hash identity
that never embeds internal identifiers.
"""
import os

# Pin single-threaded execution before any geospatial library loads GDAL.
for _thread_var in ('GDAL_NUM_THREADS', 'OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS',
                    'MKL_NUM_THREADS', 'NUMEXPR_NUM_THREADS'):
    os.environ[_thread_var] = '1'

import hashlib
import json
import math
import struct
import sys
import tempfile
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

import geopandas as gpd
import numpy as np
import pandas as pd
import pyogrio
import pyproj
import shapely
from shapely.geometry import mapping as _geometry_mapping

LEVELS = ('province', 'prefecture', 'county')
FORMATS = ('shp', 'kml', 'geojson')
YEARS = range(1949, 2027)
FIELDS = ('featureId', 'code', 'name', 'level', 'provinceCode', 'provinceName', 'year', 'kind')
SHP_FIELD_NAMES = {'provinceCode': 'provinceCd', 'provinceName': 'provinceNm'}
WGS84 = 'EPSG:4326'
_ZIP_EPOCH = (1980, 1, 1, 0, 0, 0)

# Canonical field -> source column per level, for local research GPKGs
# (R1/R2/corrected variants share these Chinese core columns). The first
# existing column wins; missing columns become empty values ("缺码" kept).
LOCAL_FIELDS = {
    'province': {'name': ('省',), 'code': ('省级码',), 'kind': ('省类型',),
                 'provinceName': ('省级', '省'), 'provinceCode': ('省级码',)},
    'prefecture': {'name': ('地名',), 'code': ('区划码',), 'kind': ('地级类',),
                   'provinceName': ('省级',), 'provinceCode': ('省级码',)},
    'county': {'name': ('地名',), 'code': ('区划码',), 'kind': ('县级类',),
               'provinceName': ('省级',), 'provinceCode': ('省级码',)},
}


def _text(value):
    """Stable text form used for identities and text formats; None stays None."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError('属性值不允许为布尔类型')
    if isinstance(value, float):
        if value != value or value in (float('inf'), float('-inf')):
            raise ValueError('属性值出现非有限数字')
        if value.is_integer():
            return str(int(value))
        return repr(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return value
    raise ValueError(f'不支持的属性值类型: {type(value).__name__}')


def _field_text(value):
    """Text for text-based formats (KML/GeoJSON identity use); None becomes ''."""
    text = _text(value)
    return '' if text is None else text


def _resolve_layer_column(columns, candidates, required, label):
    for name in candidates:
        if name in columns:
            return name
    if required:
        raise ValueError(f'{label}缺少必需字段列: {candidates[0]}（现有列: {", ".join(sorted(columns))}）')
    return None


def _read_layer(source, year, level):
    """Read one level into (records, geometries) with the public field set."""
    path = Path(source)
    candidates = (f'T{year}_{level}', level)
    available = pyogrio.list_layers(path)
    names = {str(row[0]) for row in available}
    layer = next((name for name in candidates if name in names), None)
    if layer is None:
        raise ValueError(f'{path.name} 缺少图层 {candidates[0]}')
    frame = pyogrio.read_dataframe(path, layer=layer)
    columns = list(frame.columns)
    geometry_column = frame.geometry.name

    if 'featureId' in columns:
        mode = 'public'
    else:
        mode = 'local'
    mapping = LOCAL_FIELDS[level]
    picks = {}
    for field in ('name', 'code', 'kind', 'provinceName', 'provinceCode'):
        if mode == 'public':
            picks[field] = field if field in columns else None
        else:
            picks[field] = _resolve_layer_column(
                columns, mapping[field], required=(mode == 'local' and field == 'name'),
                label=f'{layer}')

    crs = frame.crs
    if crs is None:
        raise ValueError(f'{layer} 未声明坐标系，拒绝导出')
    if not pyproj.CRS.from_user_input(crs).equals(pyproj.CRS.from_epsg(4326), ignore_axis_order=True):
        frame = frame.to_crs(WGS84)

    if mode == 'public' and 'level' in columns:
        levels = frame['level'].astype(object).where(frame['level'].notna(), None)
        if bool((levels != level).any()):
            raise ValueError(f'{layer} 中存在 level 与图层不一致的要素')

    raw_year = frame['year'] if 'year' in columns else pd.Series([year] * len(frame), index=frame.index)
    years = pd.to_numeric(raw_year, errors='coerce')
    if bool(years.isna().any()) or not bool((years.astype('int64') == year).all()):
        raise ValueError(f'{layer} 的 year 字段与目标年份 {year} 不一致')

    geometries = frame[geometry_column]
    null_geometry = geometries.isna()
    if bool(geometries.has_z.fillna(False).any()):
        geometries = gpd.GeoSeries(shapely.force_2d(geometries.to_numpy()), index=geometries.index)

    seen = {}
    records = []
    clean_geometries = []
    for position, (_, row) in enumerate(frame.iterrows()):
        values = {}
        for field in ('name', 'code', 'kind', 'provinceName', 'provinceCode'):
            column = picks[field]
            values[field] = _text(row[column]) if column is not None else None
        if values['name'] is None or values['name'] == '':
            raise ValueError(f'{layer} 第 {position + 1} 个要素缺少名称，拒绝导出')
        values['level'] = level
        values['year'] = year
        if mode == 'public':
            identity = _text(row['featureId']) if row.get('featureId') is not None else None
            if not identity:
                raise ValueError(f'{layer} 第 {position + 1} 个要素缺少 featureId')
        else:
            base = f'ctamap|{year}|{level}|{_field_text(values["code"])}|{values["name"]}'
            ordinal = seen.get(base, 0)
            seen[base] = ordinal + 1
            identity = hashlib.sha256(
                (base if ordinal == 0 else f'{base}|{ordinal}').encode('utf-8')).hexdigest()
        values['featureId'] = identity
        records.append(values)
        clean_geometries.append(None if bool(null_geometry.iloc[position]) else geometries.iloc[position])
    return records, clean_geometries


def _geometry_object(geometry, label):
    if geometry is None:
        return None
    kind = geometry.geom_type
    if kind not in ('Polygon', 'MultiPolygon'):
        raise ValueError(f'{label} 几何类型不受支持: {kind}')
    return geometry


def _coordinate(value):
    """Shortest exact round-trip text for a double, without exponent notation."""
    value = float(value)
    text = repr(value)
    if 'e' in text or 'E' in text:
        text = f'{value:.20f}'.rstrip('0')
        if text.endswith('.'):
            text += '0'
    if text in ('-0.0', '-0'):
        text = '0.0'
    return text


def _kml_rings(polygon):
    rings = [('outerBoundaryIs', polygon.exterior)]
    rings.extend(('innerBoundaryIs', interior) for interior in polygon.interiors)
    parts = []
    for tag, ring in rings:
        coordinates = ' '.join(f'{_coordinate(x)},{_coordinate(y)}' for x, y in ring.coords)
        parts.append(
            f'<{tag}><LinearRing><coordinates>{escape(coordinates)}</coordinates>'
            f'</LinearRing></{tag}>')
    return '<Polygon>' + ''.join(parts) + '</Polygon>'


def _kml_placemark(record, geometry):
    data = ''.join(
        f'<Data name="{field}"><value>{escape(_field_text(record[field]))}</value></Data>'
        for field in FIELDS)
    if geometry is None:
        body = ''
    elif geometry.geom_type == 'Polygon':
        body = _kml_rings(geometry)
    else:
        body = '<MultiGeometry>' + ''.join(_kml_rings(item) for item in geometry.geoms) + '</MultiGeometry>'
    return (f'<Placemark><name>{escape(_field_text(record["name"]))}</name>'
            f'<ExtendedData>{data}</ExtendedData>{body}</Placemark>')


def _kml_bytes(year, level, records, geometries):
    placemarks = ''.join(
        _kml_placemark(record, _geometry_object(geometry, f'{level}/{record["featureId"]}'))
        for record, geometry in zip(records, geometries))
    document = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<kml xmlns="http://www.opengis.net/kml/2.2"><Document>'
        f'<name>CTAmap {year} {level}</name>{placemarks}</Document></kml>')
    return document.encode('utf-8')


def _geojson_geometry(geometry):
    if geometry is None:
        return None
    # Public downloads coerce every feature to MultiPolygon; single-part
    # geometries are written back as Polygon so outputs round-trip cleanly.
    if geometry.geom_type == 'MultiPolygon' and len(geometry.geoms) == 1:
        geometry = geometry.geoms[0]
    mapping = _geometry_mapping(geometry)
    return {'type': mapping['type'], 'coordinates': _json_coordinates(mapping['coordinates'])}


def _json_coordinates(node):
    if isinstance(node, tuple):
        return [_json_coordinates(item) for item in node]
    return node


def _geojson_bytes(records, geometries):
    features = []
    for record, geometry in zip(records, geometries):
        features.append({
            'type': 'Feature',
            'properties': {field: record[field] for field in FIELDS},
            'geometry': _geojson_geometry(geometry),
        })
    collection = {'type': 'FeatureCollection', 'features': features}
    return json.dumps(collection, ensure_ascii=False, allow_nan=False,
                      separators=(',', ':')).encode('utf-8')


def _shapefile_paths(staging, year, level, records, geometries):
    data = {}
    for field in FIELDS:
        column = SHP_FIELD_NAMES.get(field, field)
        if field == 'year':
            data[column] = pd.array([record[field] for record in records], dtype='int32')
        else:
            data[column] = [_field_text(record[field]) for record in records]
    clean = [None if geometry is None or geometry.is_empty else
             _geometry_object(geometry, f'{level} #{position + 1}')
             for position, geometry in enumerate(geometries)]
    frame = gpd.GeoDataFrame(data, geometry=clean, crs=WGS84)
    base = staging / f'CTAmap_{year}_{level}'
    # GDAL's shapefile writer re-organizes rings by nesting analysis and can
    # misclassify degenerate or boundary-touching shells as holes (e.g.
    # 1995 淮南市/马山区), producing 3-parts-to-2 and "hole outside shell"
    # read-backs. Write .dbf/.prj/.cpg via GDAL, then replace .shp/.shx with
    # our own bytes that keep the source ring structure and orient rings
    # explicitly per the shapefile convention (shells clockwise, holes
    # counter-clockwise).
    pyogrio.write_dataframe(frame, base.with_suffix('.shp'), driver='ESRI Shapefile',
                            encoding='UTF-8')
    _write_native_shp_shx(base.with_suffix('.shp'), clean)
    # Check the actual GDAL reader, not an approximation of its ring classifier.
    readback = pyogrio.read_dataframe(base.with_suffix('.shp'), encoding='UTF-8').geometry
    residuals = []
    for index, (original, actual) in enumerate(zip(clean, readback)):
        if _same_geometry(original, actual):
            continue
        if original is None:
            raise ValueError(f'{level}: GDAL returned unexpected geometry')
        polygons = [original] if original.geom_type == 'Polygon' else list(original.geoms)
        actual_polygons = [] if actual is None or actual.is_empty else ([actual] if actual.geom_type == 'Polygon' else list(actual.geoms))
        retained, removed = [], []
        def same_ring(a, b):
            return bool(shapely.equals_exact(shapely.normalize(a), shapely.normalize(b), 0.0))
        actual_shells = [item.exterior for item in actual_polygons]
        actual_holes = [ring for item in actual_polygons for ring in item.interiors]
        for polygon in polygons:
            shell = polygon.exterior
            if not any(same_ring(shell, r) for r in actual_shells):
                if not any(same_ring(shell, r) for r in actual_holes) or abs(_robust_area(list(shell.coords))) >= 1e-14:
                    raise ValueError(f'{level}/{records[index]["featureId"]}: unresolvable exterior mismatch')
                removed.append('exterior')
                continue
            holes = []
            for ring in polygon.interiors:
                if any(same_ring(ring, r) for r in actual_holes):
                    holes.append(ring.coords)
                elif any(same_ring(ring, r) for r in actual_shells) and abs(_robust_area(list(ring.coords))) < 1e-14:
                    removed.append('hole')
                else:
                    raise ValueError(f'{level}/{records[index]["featureId"]}: unresolvable hole mismatch')
            retained.append(shapely.Polygon(shell.coords, holes))
        if not removed or not retained:
            raise ValueError(f'{level}/{records[index]["featureId"]}: GDAL mismatch cannot be safely isolated')
        clean[index] = shapely.MultiPolygon(retained) if len(retained) > 1 else retained[0]
        residuals.append({'featureId': records[index]['featureId'], 'geometry': _geometry_mapping(original), 'removed': removed})
    if residuals:
        _write_native_shp_shx(base.with_suffix('.shp'), clean)
        verified = pyogrio.read_dataframe(base.with_suffix('.shp'), encoding='UTF-8').geometry
        if any(not _same_geometry(expected, actual) for expected, actual in zip(clean, verified)):
            raise ValueError(f'{level}: GDAL geometry mismatch after isolating small parts')
    members = []
    for suffix in ('.shp', '.shx', '.dbf', '.prj', '.cpg'):
        path = base.with_suffix(suffix)
        if not path.is_file():
            raise ValueError(f'{base.name} 未生成 {suffix}')
        members.append((base.name + suffix, path.read_bytes()))
    if residuals:
        payload = {'description': 'SHP兼容版省略被GDAL误判的极小环；以下按featureId保存完整原始几何，替换SHP几何即可无损还原。',
                   'level': level, 'year': year, 'parts': residuals}
        members.append((base.name + '_small_parts.json', json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8')))
    return members


def _same_geometry(left, right):
    def normalize(g):
        if g is None or g.is_empty:
            return None
        g = shapely.normalize(g)
        return g.geoms[0] if g.geom_type == 'MultiPolygon' and len(g.geoms) == 1 else g
    left, right = normalize(left), normalize(right)
    return left is None and right is None or left is not None and right is not None and bool(shapely.equals_exact(left, right, 0.0))


def _ring_is_ccw(coords):
    """Signed-area orientation of a closed coordinate list (matches readers)."""
    x0, y0 = coords[0][:2]
    return math.fsum((a[0] - x0) * (b[1] - y0) - (b[0] - x0) * (a[1] - y0)
                     for a, b in zip(coords, coords[1:])) > 0.0


def _robust_area(coords):
    """Area magnitude via coordinates translated to the first vertex, immune
    to the catastrophic cancellation that makes degenerate ring orientation
    ambiguous for readers."""
    points = np.asarray(coords, dtype='float64')
    xs = points[:, 0] - points[0, 0]
    ys = points[:, 1] - points[0, 1]
    return 0.5 * float(np.sum(xs[:-1] * ys[1:] - xs[1:] * ys[:-1]))


# OGRLineString::isClockwise uses an EPSILON neighborhood around the pivot to
# decide whether to fall back to the (cancellation-prone) Green formula.
_OGR_PIVOT_EPSILON = 1e-5


def _ogr_is_clockwise(coords):
    """Exact emulation of OGRLineString::isClockwise (GDAL 3.x), the verdict
    GDAL's shapefile reader uses to classify a ring as exterior or hole."""
    pts = [(float(x), float(y)) for x, y in coords]
    n = len(pts)
    if n < 2:
        return True
    # Lowest-rightmost vertex among all but the closing duplicate.
    pivot = 0
    use_fallback = False
    for i in range(1, n - 1):
        if pts[i][1] < pts[pivot][1] or (pts[i][1] == pts[pivot][1] and pts[i][0] > pts[pivot][0]):
            pivot = i
            use_fallback = False
        elif pts[i][1] == pts[pivot][1] and pts[i][0] == pts[pivot][0]:
            use_fallback = True
    prev = pivot - 1 if pivot >= 1 else n - 2
    nxt = pivot + 1 if pivot + 1 < n - 1 else 0
    if (abs(pts[prev][0] - pts[pivot][0]) < _OGR_PIVOT_EPSILON and
            abs(pts[prev][1] - pts[pivot][1]) < _OGR_PIVOT_EPSILON):
        use_fallback = True
    if (abs(pts[nxt][0] - pts[pivot][0]) < _OGR_PIVOT_EPSILON and
            abs(pts[nxt][1] - pts[pivot][1]) < _OGR_PIVOT_EPSILON):
        use_fallback = True
    if not use_fallback:
        dx0 = pts[prev][0] - pts[pivot][0]
        dy0 = pts[prev][1] - pts[pivot][1]
        dx1 = pts[nxt][0] - pts[pivot][0]
        dy1 = pts[nxt][1] - pts[pivot][1]
        cross = dx1 * dy0 - dx0 * dy1
        if cross > 0:
            return False
        if cross < 0:
            return True
    # Green formula fallback (numerically unstable for degenerate rings).
    total = pts[0][0] * (pts[1][1] - pts[n - 1][1])
    for i in range(1, n - 1):
        total += pts[i][0] * (pts[i + 1][1] - pts[i - 1][1])
    total += pts[n - 1][0] * (pts[0][1] - pts[n - 2][1])
    return total < 0


def _closed_ring_coords(ring, expect_ccw):
    """Closed coordinate list oriented per role: shells CW, holes CCW."""
    coords = [tuple(point) for point in ring.coords]
    if coords[0] != coords[-1]:
        coords.append(coords[0])
    if _ring_is_ccw(coords) != expect_ccw:
        coords = coords[::-1]
    # A cyclic shift preserves all coordinates and the ring direction, but can
    # avoid cancellation in GDAL's orientation fallback for very small rings.
    if _ogr_is_clockwise(coords) == expect_ccw:
        for start in range(1, len(coords) - 1):
            rotated = coords[start:-1] + coords[:start] + [coords[start]]
            if _ogr_is_clockwise(rotated) != expect_ccw:
                return rotated
    return coords


def _rings_for_shapefile(geometry):
    if geometry is None:
        return None
    polygons = [geometry] if geometry.geom_type == 'Polygon' else list(geometry.geoms)
    rings = []
    for polygon in polygons:
        rings.append(_closed_ring_coords(polygon.exterior, expect_ccw=False))
        for interior in polygon.interiors:
            rings.append(_closed_ring_coords(interior, expect_ccw=True))
    return rings


def _native_shape_record(shape_number, rings):
    if rings is None:
        content = struct.pack('<i', 0)
    else:
        flat = [coordinate for ring in rings for coordinate in ring]
        points = np.array(flat, dtype='<f8')
        starts = [0]
        for ring in rings[:-1]:
            starts.append(starts[-1] + len(ring))
        parts = np.array(starts, dtype='<i4')
        content = (
            struct.pack('<i4d2i', 5, float(points[:, 0].min()), float(points[:, 1].min()),
                        float(points[:, 0].max()), float(points[:, 1].max()),
                        len(rings), len(points))
            + parts.tobytes() + points.tobytes())
    return struct.pack('>ii', shape_number, len(content) // 2) + content


def _shape_header(total_length_words, box):
    header = struct.pack('>i5i', 9994, 0, 0, 0, 0, 0)
    header += struct.pack('>i', total_length_words)
    header += struct.pack('<2i', 1000, 5)
    header += struct.pack('<4d', *box)
    header += struct.pack('<4d', 0.0, 0.0, 0.0, 0.0)
    return header


def _global_box(ring_sets):
    boxes = []
    for rings in ring_sets:
        if rings:
            flat = [coordinate for ring in rings for coordinate in ring]
            points = np.array(flat, dtype='<f8')
            boxes.append((float(points[:, 0].min()), float(points[:, 1].min()),
                          float(points[:, 0].max()), float(points[:, 1].max())))
    if not boxes:
        return (0.0, 0.0, 0.0, 0.0)
    return (min(box[0] for box in boxes), min(box[1] for box in boxes),
            max(box[2] for box in boxes), max(box[3] for box in boxes))


def _write_native_shp_shx(shp_path, geometries):
    ring_sets = [_rings_for_shapefile(geometry) for geometry in geometries]
    records = [_native_shape_record(index + 1, rings) for index, rings in enumerate(ring_sets)]
    box = _global_box(ring_sets)
    shp = bytearray(_shape_header((100 + sum(len(record) for record in records)) // 2, box))
    offsets = []
    for record in records:
        offsets.append(len(shp) // 2)
        shp += record
    shx = bytearray(_shape_header((100 + 8 * len(records)) // 2, box))
    for offset, record in zip(offsets, records):
        shx += struct.pack('>ii', offset, (len(record) - 8) // 2)
    shp_path.write_bytes(bytes(shp))
    shx_path = shp_path.with_suffix('.shx')
    shx_path.write_bytes(bytes(shx))


def _missing_list_bytes(year, level, records):
    lines = [f'CTAmap {year} {level}: 以下要素在源数据中缺少几何，仅保留属性，共 {len(records)} 条。']
    lines.extend(f'{_field_text(record["code"])}\t{_field_text(record["name"])}'
                 for record in records)
    return ('\n'.join(lines) + '\n').encode('utf-8')


def _readme_bytes(year, fmt):
    lines = [
        f'CTAmap {year} 年度行政区划数据（{fmt.upper()} 格式）',
        '',
        '内容：省级行政区（province）、地级行政区（prefecture）、县级行政区（county）三个独立数据集。',
        '坐标系：WGS84（EPSG:4326），二维经纬度。文本编码：UTF-8；SHP 通过 .cpg 声明编码。',
        '',
        '公共字段：',
        '  featureId    要素稳定标识（公开数据集沿用公开标识）',
        '  code         六位行政区划代码；个别要素在源数据中无代码，保留为空',
        '  name         名称',
        '  level        层级：province / prefecture / county',
        '  provinceCode 省级行政区划代码（SHP 中字段名缩写为 provinceCd）',
        '  provinceName 省级名称（SHP 中字段名缩写为 provinceNm）',
        '  year         年份',
        '  kind         行政区类型',
        '',
        'KML 中属性存放于 Placemark/ExtendedData；GeoJSON 属性位于 properties；',
        '若存在缺少几何的要素，其属性仍完整保留，几何为空，并附“缺失几何清单”文本。',
        'SHP 如附 small_parts.json，兼容版省略少量极小环；文件保存完整原始几何，按 featureId 替换可无损还原。',
    ]
    return ('\n'.join(lines) + '\n').encode('utf-8')


def _zip_entries(year, fmt, layers, staging):
    entries = [('README.txt', _readme_bytes(year, fmt))]
    for level in LEVELS:
        records, geometries = layers[level]
        missing = [record for record, geometry in zip(records, geometries) if geometry is None]
        if missing:
            print(f'CTAmap {year} {level}: {len(missing)} 条要素缺少几何，已保留属性并列入缺失清单',
                  file=sys.stderr, flush=True)
            entries.append((f'CTAmap_{year}_{level}_缺失几何清单.txt',
                            _missing_list_bytes(year, level, missing)))
        base = f'CTAmap_{year}_{level}'
        if fmt == 'shp':
            entries.extend(_shapefile_paths(staging, year, level, records, geometries))
        elif fmt == 'kml':
            entries.append((base + '.kml', _kml_bytes(year, level, records, geometries)))
        else:
            entries.append((base + '.geojson', _geojson_bytes(records, geometries)))
    return entries


def _zip_info(name):
    info = zipfile.ZipInfo(name, date_time=_ZIP_EPOCH)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = 0o644 << 16
    return info


def _kml_chunks(year, level, records, geometries):
    """Yield the exact KML bytes one placemark at a time."""
    yield ('<?xml version="1.0" encoding="UTF-8"?>\n'
           '<kml xmlns="http://www.opengis.net/kml/2.2"><Document>'
           f'<name>CTAmap {year} {level}</name>').encode('utf-8')
    for record, geometry in zip(records, geometries):
        yield _kml_placemark(
            record, _geometry_object(geometry, f'{level}/{record["featureId"]}')
        ).encode('utf-8')
    yield b'</Document></kml>'


def _geojson_chunks(records, geometries):
    """Yield the exact GeoJSON bytes one feature at a time.

    Byte-identical to json.dumps(collection, ensure_ascii=False,
    allow_nan=False, separators=(',', ':')) without holding the whole
    FeatureCollection or a single large Unicode string.
    """
    yield b'{"type":"FeatureCollection","features":['
    first = True
    for record, geometry in zip(records, geometries):
        feature = {
            'type': 'Feature',
            'properties': {field: record[field] for field in FIELDS},
            'geometry': _geojson_geometry(geometry),
        }
        payload = json.dumps(feature, ensure_ascii=False, allow_nan=False,
                             separators=(',', ':')).encode('utf-8')
        if not first:
            yield b','
        first = False
        yield payload
    yield b']}'


def _missing_list_chunks(year, level, records, geometries):
    missing_count = sum(1 for geometry in geometries if geometry is None)
    yield (f'CTAmap {year} {level}: 以下要素在源数据中缺少几何，仅保留属性，'
           f'共 {missing_count} 条。\n').encode('utf-8')
    for record, geometry in zip(records, geometries):
        if geometry is None:
            yield (f'{_field_text(record["code"])}\t'
                   f'{_field_text(record["name"])}\n').encode('utf-8')


def build_archive(source, year, fmt, target):
    """Convert one annual GPKG into a SHP/KML/GeoJSON ZIP (see module docstring).

    One layer is read at a time and KML/GeoJSON members are streamed feature
    by feature into the ZIP writer. Byte output (ZIP and every member) matches
    the previous in-memory writer; failure leaves source and old target intact.
    """
    source = Path(source)
    target = Path(target)
    if fmt not in FORMATS:
        raise ValueError(f'format 必须是 {"、".join(FORMATS)}')
    if isinstance(year, bool) or not isinstance(year, int) or year not in YEARS:
        raise ValueError(f'year 必须是 {YEARS[0]}–{YEARS[-1]} 的整数')
    if not source.is_file():
        raise ValueError(f'源文件不存在: {source.name}')
    if target.resolve() == source.resolve():
        raise ValueError('输出与源文件不能相同')

    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_name(target.name + '.part')
    try:
        with tempfile.TemporaryDirectory(prefix=f'ctamap-{year}-{fmt}-', dir=target.parent) as staging:
            with zipfile.ZipFile(part, 'w', zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
                names = set()

                def add_stream(name, chunks):
                    if name in names:
                        raise ValueError('ZIP 条目名重复')
                    names.add(name)
                    info = _zip_info(name)
                    with archive.open(info, 'w') as stream:
                        for chunk in chunks:
                            if chunk:
                                stream.write(chunk)

                add_stream('README.txt', (_readme_bytes(year, fmt),))
                for level in LEVELS:
                    records, geometries = _read_layer(source, year, level)
                    try:
                        missing_count = sum(1 for geometry in geometries if geometry is None)
                        if missing_count:
                            print(f'CTAmap {year} {level}: {missing_count} 条要素缺少几何，已保留属性并列入缺失清单',
                                  file=sys.stderr, flush=True)
                            add_stream(f'CTAmap_{year}_{level}_缺失几何清单.txt',
                                       _missing_list_chunks(year, level, records, geometries))
                        base = f'CTAmap_{year}_{level}'
                        if fmt == 'shp':
                            for name, payload in _shapefile_paths(
                                    Path(staging), year, level, records, geometries):
                                add_stream(name, (payload,))
                        elif fmt == 'kml':
                            add_stream(base + '.kml', _kml_chunks(year, level, records, geometries))
                        else:
                            add_stream(base + '.geojson', _geojson_chunks(records, geometries))
                    finally:
                        del records, geometries
        with zipfile.ZipFile(part) as archive:
            if archive.testzip() is not None:
                raise ValueError(f'输出 ZIP 校验失败: {target.name}')
        os.replace(part, target)
    finally:
        if part.exists():
            try:
                part.unlink()
            except OSError:
                pass


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 4:
        print('用法: python -B tools/annual_formats.py <source.gpkg> <year> <shp|kml|geojson> <out.zip>',
              file=sys.stderr)
        return 2
    build_archive(Path(argv[0]), int(argv[1]), argv[2], Path(argv[3]))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
