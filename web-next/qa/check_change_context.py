"""核对历史条文中的上级市，遇到同名市辖区时不自动推断归属。"""
import json
import os
import sys
from collections import defaultdict
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMMON = {'城区', '郊区', '市中区', '东区', '西区', '南区', '北区', '西城区', '东城区', '矿区', '新区'}


@lru_cache(maxsize=3)
def cities(year):
    path = ROOT / 'runtime/cloud-release/packages' / str(year) / 'search.json'
    result = defaultdict(list)
    for row in json.loads(path.read_text(encoding='utf8'))['results']:
        if row['level'] == 'prefecture' and row['code'] and row['name'].endswith('市'):
            result[row['provinceCode']].append((row['name'], row['code'][:4]))
    return result


def findings(events):
    for event in events:
        if not (event['before'] or event['after']):
            yield event['id'], '未关联地图'
        for side in ('before', 'after'):
            link = event[side]
            if not link or link['level'] != 'county' or link['name'] not in COMMON:
                continue
            # 仅做冲突筛查，不用代码前缀替代历史隶属关系或修改数据。
            parents = {prefix for name, prefix in cities(link['year'])[link['provinceCode']]
                       if name in event['title']}
            if parents and (link['code'] or '')[:4] not in parents:
                yield event['id'], side + ' 同名区县的市码与条文冲突'


def check_diffs():
    config_present = "CTAMAP_METADATA_CONSUMER_CONFIG" in os.environ
    sha_present = "CTAMAP_METADATA_CONSUMER_CONFIG_SHA256" in os.environ
    if config_present or sha_present:
        config_path = os.environ.get("CTAMAP_METADATA_CONSUMER_CONFIG", "")
        config_sha = os.environ.get("CTAMAP_METADATA_CONSUMER_CONFIG_SHA256", "")
        if not config_present or not sha_present or not config_path.strip() or not config_sha.strip():
            raise ValueError("metadata_consumer_config_incomplete")
        tools_dir = str(Path(__file__).resolve().parents[1] / "tools")
        if tools_dir not in sys.path:
            sys.path.insert(0, tools_dir)
        try:
            import native_metadata_consumer_pin as consumer_pin
            consumer_pin.verify_consumer_entry("diffs", diff_root_override=str(ROOT / "public"))
        except Exception as exc:
            raise ValueError(f"metadata pin invalid: {getattr(exc, 'code', exc)}") from exc
    previous = {}
    seen = set()
    links = 0
    for year in range(1949, 2027):
        path = ROOT / 'runtime/cloud-release/packages' / str(year) / 'search.json'
        rows = json.loads(path.read_text(encoding='utf8'))['results']
        current = {row['featureId']: row for row in rows}
        if not current or len(current) != len(rows):
            raise ValueError(f'{year} 年地图索引为空或标识重复')
        path = ROOT / 'public/changes/diffs' / f'{year}.json'
        diffs = json.loads(path.read_text(encoding='utf8'))
        if not isinstance(diffs, list) or (year == 1949 and diffs):
            raise ValueError(f'{year} 年差异格式或基准年错误')
        for diff in diffs:
            if diff['id'] in seen or diff['year'] != year or not (diff['before'] or diff['after']):
                raise ValueError(f'{year} 年差异标识、年份或图形缺失')
            seen.add(diff['id'])
            for side, index in [('before', previous), ('after', current)]:
                link = diff[side]
                if link is not None:
                    if index.get(link['featureId']) != link:
                        raise ValueError(f'{year} 年差异 {side} 与地图不一致')
                    links += 1
        previous = current
    print(f'年度差异 {len(seen)} 条，关联 {links} 个图形')


if __name__ == '__main__':
    check_diffs()
    index = ROOT / 'public/changes/index.json'
    events = json.loads(index.read_text(encoding='utf8'))
    errors = list(findings(events))
    for error in errors[:30]:
        print(*error)
    print(f'核查 {len(events)} 条，需复核 {len(errors)} 项')
    raise SystemExit(int(bool(errors) or not events))
