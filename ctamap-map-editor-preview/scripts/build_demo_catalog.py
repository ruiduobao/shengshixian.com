"""Build the public preview from pinned, open county-boundary samples only."""

import argparse
import hashlib
import json
from pathlib import Path
import sys
from uuid import NAMESPACE_URL, uuid5

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_local_catalog import add_bounds, compact, pin_to_one_cpu


DEMO = Path(__file__).resolve().parents[1] / 'assets' / 'catalog' / 'demo'
LICENSE = 'Open Data Commons Open Database License 1.0'
LICENSE_URL = 'https://opendatacommons.org/licenses/odbl/1-0/'
OSM_CREDITS = '© OpenStreetMap contributors'
GB_ATTRIBUTION = f'geoBoundaries gbOpen · Lee Beryman · {OSM_CREDITS}'
GB_META = 'https://www.geoboundaries.org/api/current/gbOpen/CHN/ADM3/'
GB_SOURCE = ('https://www.geoboundaries.org/data/snapshots/'
             '1c423398df24ddf6e730b116567d2181c9782778d0459c3f3b76ca2f9f12b6bc/'
             'gbOpen/CHN/ADM3/geoBoundaries-CHN-ADM3_simplified.geojson')
GB_SHA256 = '9ba89add862d9fd54bc414f1ceaa30598b483a91b5905541b87d564319e04c40'
OSM_MIRROR = 'https://polygons.openstreetmap.fr'
OSM_DATE = '2026-11-27'
PROVINCES = {'110000': '北京市', '310000': '上海市'}
CITY_CENTERS = {
    '110000': (116.3975, 39.9087),  # Tian'anmen Square, Beijing
    '310000': (121.4754, 31.2284),  # People's Square, Shanghai
}
GB_SAMPLES = {
    '62558664B68263371825694': ('110000', '东城区', 'Dongcheng District'),
    '62558664B44927070892501': ('110000', '西城区', 'Xicheng District'),
    '62558664B9496053300630': ('110000', '海淀区', 'Haidian District'),
    '62558664B74959469394402': ('110000', '朝阳区', 'Chaoyang District'),
    '62558664B15620574866891': ('310000', '黄浦区', 'Huangpu District'),
    '62558664B60000117234666': ('310000', '静安区', "Jing'an District"),
    '62558664B58068800824486': ('310000', '徐汇区', 'Xuhui District'),
    '62558664B37655815188257': ('310000', '普陀区', 'Putuo District'),
}
OSM_SAMPLES = {
    '5505984': ('110000', '海淀区', '23:00:19.842317',
                'ec3f0d11bbcd3e41092dfe71d9336fdc4d53f0ec3c0203905183d11d248eb8c6'),
    '568660': ('110000', '西城区', '23:01:04.066937',
               'fd10de30916bf154fe295d0e0fc1f6226241feac9f1c6c9b42e662ba675fbcdb'),
    '1278188': ('310000', '徐汇区', '23:01:14.625395',
                '69a2450d7c6d01672d975949c95ed1d4a80a154e91b97c82a8c9f4b81c62a70e'),
    '398353': ('310000', '静安区', '23:01:22.957468',
               '17cb60ccfbe34f7e630c91895ab43065952aafd718a88be293c93ca3bb8a7180'),
}


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(compact(data) + '\n', encoding='utf-8')


def demo_feature(year, source, province, name, source_name, source_id, geometry, shapely):
    observation = f'{source["id"]}|{year}|{source_id}'
    key = str(uuid5(NAMESPACE_URL, f'ctamap-demo|feature|{observation}'))
    entity = str(uuid5(NAMESPACE_URL, f'ctamap-demo|entity|{observation}'))
    native = shapely.from_geojson(compact(geometry))
    if native.geom_type not in ('Polygon', 'MultiPolygon') or native.is_empty or not native.is_valid:
        raise ValueError(f'Invalid upstream demo polygon {key}')
    reduced = native.simplify(0.0004, preserve_topology=True)
    if not reduced.is_valid:
        reduced = native
    geom = shapely.orient_polygons(reduced)
    return {
        'type': 'Feature', 'id': key, 'bbox': geom.bounds,
        'properties': {'featureId': key, 'entityId': entity, 'year': year,
                       'provinceCode': province, 'provinceName': PROVINCES[province],
                       'code': source_id, 'name': name, 'kind': '区', 'level': 'county',
                       'identity': {'status': 'demo-observation', 'kind': '区', 'sourceId': source_id,
                                    'sourceName': source_name, 'isCarrier': False, 'crossYearLink': False}},
        'geometry': json.loads(shapely.to_geojson(geom)),
    }


def read_pinned(path, checksum):
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != checksum:
        raise ValueError(f'Download does not match the pinned public source: {path.name}')
    return json.loads(raw)


def gb_features(path, shapely):
    document = read_pinned(path, GB_SHA256)
    source = {'id': 'gbopen-chn-adm3', 'datasetId': 'CHN-ADM3-62558664',
              'title': 'geoBoundaries gbOpen 中国 ADM3 样本',
              'attribution': GB_ATTRIBUTION, 'metadataUrl': GB_META, 'dataUrl': GB_SOURCE,
              'inputSha256': GB_SHA256, 'license': LICENSE,
              'licenseUrl': LICENSE_URL, 'attributionUrl': 'https://www.openstreetmap.org/copyright',
              'changes': '按源 shapeID 筛选，增加中文显示名和演示 ID，再简化并规范多边形环方向。'}
    features = []
    remaining = dict(GB_SAMPLES)
    for row in document['features']:
        source_id = row['properties']['shapeID']
        if source_id not in remaining:
            continue
        province, name, source_name = remaining.pop(source_id)
        if row['properties']['shapeName'] != source_name:
            raise ValueError(f'Demo upstream name differs for {source_id}')
        features.append(demo_feature(2017, source, province, name, source_name, source_id, row['geometry'], shapely))
    if remaining:
        raise ValueError(f'Features missing from pinned gbOpen source: {sorted(remaining)}')
    return {'year': 2017, 'label': '2017 · geoBoundaries 来源标注年份', 'source': source}, features


def osm_features(directory, shapely):
    source = {'id': 'osm-polygons-mirror', 'title': 'OpenStreetMap 行政边界镜像样本',
              'attribution': OSM_CREDITS, 'metadataUrl': f'{OSM_MIRROR}/', 'license': LICENSE,
              'licenseUrl': LICENSE_URL, 'attributionUrl': 'https://www.openstreetmap.org/copyright',
              'changes': '按 OSM relation ID 筛选，增加本地化显示名和演示 ID，再简化并规范多边形环方向。',
              'inputs': []}
    features = []
    year = int(OSM_DATE[:4])
    for relation_id, (province, name, time, checksum) in OSM_SAMPLES.items():
        source_id = f'relation/{relation_id}'
        data_url = f'{OSM_MIRROR}/get_geojson.py?id={relation_id}&params=0'
        metadata_url = f'{OSM_MIRROR}/index.py?id={relation_id}'
        timestamp = f'{OSM_DATE} {time}'
        geometry = read_pinned(directory / f'osm-{relation_id}.json', checksum)
        feature = demo_feature(year, source, province, name, name, source_id, geometry, shapely)
        feature['properties']['identity'].update({'observedAt': timestamp, 'sourceUrl': f'https://www.openstreetmap.org/{source_id}'})
        features.append(feature)
        source['inputs'].append({'id': source_id, 'mirrorTimestamp': timestamp,
                                 'metadataUrl': metadata_url, 'dataUrl': data_url, 'inputSha256': checksum})
    return {'year': year, 'date': OSM_DATE, 'label': f'{OSM_DATE} · OpenStreetMap 镜像快照', 'source': source}, features


def write_year(entry, features):
    provinces = []
    for code, name in PROVINCES.items():
        members = sorted((f for f in features if f['properties']['provinceCode'] == code), key=lambda f: f['id'])
        if not members:
            continue
        bounds = None
        for feature in members:
            bounds = add_bounds(bounds, feature['bbox'])
        url = f'shards/{entry["year"]}/{code}.geojson'
        path = DEMO / url
        shard = {'type': 'FeatureCollection', 'bbox': bounds, 'source': entry['source'], 'features': members}
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with path.open('x', encoding='utf-8') as file:
                file.write(compact(shard) + '\n')
        except FileExistsError:
            if json.loads(path.read_bytes()) != json.loads(compact(shard)):
                raise ValueError(f'Existing demo baseline differs from the source build: {url}. Use --manifest-only to refresh its view.')
        provinces.append({'code': code, 'name': name, 'count': len(members), 'bbox': bounds, 'url': url})
    return {**entry, 'provinces': provinces}


def update_views(manifest, shapely):
    for entry in manifest['years']:
        for province in entry['provinces']:
            city_center = CITY_CENTERS.get(province['code'])
            if city_center is None:
                continue
            center = shapely.Point(city_center)
            path = (DEMO / province['url']).resolve()
            if not path.is_relative_to(DEMO) or path.suffix != '.geojson':
                raise ValueError(f'Invalid demo shard path: {province["url"]}')
            shard = json.loads(path.read_bytes())
            features = shard['features']
            if (shard['type'] != 'FeatureCollection' or not features
                    or len(features) != province['count'] or shard['bbox'] != list(province['bbox'])):
                raise ValueError(f'Demo shard differs from its manifest entry: {province["url"]}')
            bounds = None
            label_points = {}
            for feature in features:
                feature_id = feature['properties']['featureId']
                if not feature_id or feature_id != feature['id'] or feature_id in label_points:
                    raise ValueError(f'Invalid or repeated demo feature ID in {province["url"]}')
                geometry = shapely.from_geojson(compact(feature['geometry']))
                if geometry.geom_type not in ('Polygon', 'MultiPolygon') or geometry.is_empty or not geometry.is_valid:
                    raise ValueError(f'Invalid demo polygon for {feature_id}')
                parts = geometry.geoms if geometry.geom_type == 'MultiPolygon' else (geometry,)
                urban_part = min(parts, key=center.distance)
                bounds = add_bounds(bounds, urban_part.bounds)
                label_points[feature_id] = urban_part.representative_point().coords[0]
            province.update(viewBbox=bounds, labelPoints=label_points)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--gbopen', type=Path, help='pinned CHN ADM3 simplified GeoJSON')
    parser.add_argument('--osm-dir', type=Path, help='directory with the four pinned osm-ID.json files')
    parser.add_argument('--manifest-only', action='store_true', help='refresh view metadata from the existing GeoJSON shards')
    args = parser.parse_args()
    if not args.manifest_only and (args.gbopen is None or args.osm_dir is None):
        parser.error('Supply --gbopen and --osm-dir for a source build, or use --manifest-only')
    pin_to_one_cpu()
    import shapely

    index_path = DEMO / 'index.json'
    if args.manifest_only:
        manifest = json.loads(index_path.read_bytes())
    else:
        snapshots = (gb_features(args.gbopen, shapely), osm_features(args.osm_dir, shapely))
        manifest = {
            'schemaVersion': 1, 'mode': 'demo', 'distribution': 'public-open',
            'label': '开放县界演示 · 北京和上海部分区',
            'notice': '依据各来源标注的观测时间，仅展示选取样本。演示 ID 按来源和年份隔离，未建立跨年实体关系。',
            'attribution': GB_ATTRIBUTION, 'license': LICENSE, 'licenseUrl': LICENSE_URL,
            'years': [write_year(*snapshot) for snapshot in snapshots],
        }
    update_views(manifest, shapely)
    write_json(index_path, manifest)


if __name__ == '__main__':
    main()
