"""Offline identities for CTAmap's annual native administrative features."""

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import json
from typing import NamedTuple
from unicodedata import normalize
from uuid import UUID, uuid5


Key = tuple[int, str, int]
LEVELS = ('province', 'prefecture', 'county')
_LEVEL = {
    'province': 'province', 'prov': 'province', '省': 'province', '省级': 'province',
    'prefecture': 'prefecture', 'pref': 'prefecture', '地': 'prefecture', '地级': 'prefecture',
    'county': 'county', '县': 'county', '县级': 'county',
}
_PARENT = {'prefecture': 'province', 'county': 'prefecture'}
_NAMESPACE = UUID('a0132c08-3854-5b83-871b-e4c9ba57ec57')
_CARRIER_TYPES = {
    '不统计', '非行政聚合', '制图占位', '未回归过渡地区', '办事处', '管理区(非建制)',
    '省直辖县级行政区划', '市辖区汇总', '地级市(直管)', 'carrier', 'coverage_carrier',
}
_FORMAL_TYPES = {
    'province': ('特别行政区', '自治区', '直辖市', '省'),
    'prefecture': ('自治州', '地区', '盟', '市'),
    'county': ('自治县', '自治旗', '林区', '特区', '区', '旗', '县', '市'),
}
_KIND_ALIASES = {
    '地级市': '市', '不设区地级市': '市', '县级市': '市', '市辖区': '区',
}


class Identity(NamedTuple):
    entity_id: str
    feature_id: str


@dataclass(frozen=True)
class Relation:
    kind: str
    from_key: Key
    to_key: Key
    from_entity_id: str
    to_entity_id: str
    source: str
    detail: str
    evidence_status: str = 'verified'


@dataclass(frozen=True)
class Candidate:
    from_key: Key | None
    to_key: Key | None
    reason: str
    detail: str


@dataclass(frozen=True)
class Continuation:
    from_key: Key
    reason: str
    detail: str
    evidence_status: str


@dataclass(frozen=True)
class Revision:
    key: Key
    old_entity_id: str
    entity_id: str
    reason: str


@dataclass(frozen=True)
class IdentityResult:
    identities: dict[Key, Identity]
    relations: tuple[Relation, ...]
    candidates: tuple[Candidate, ...]
    continuations: dict[Key, Continuation]
    revisions: tuple[Revision, ...]
    native_keys: dict[Key, str]


class _Row(NamedTuple):
    key: Key
    code: str
    name: str
    kind: str
    parent_code: str
    parent_fid: int | None
    province_code: str
    parent_kind: str
    native_key: str
    carrier: bool
    starts_entity: bool
    ends_entity: bool


class _Unit(NamedTuple):
    code: str
    names: tuple[str, ...]
    parent_code: str
    alternative_codes: tuple[str, ...] = ()


class _NamedCase(NamedTuple):
    year: int
    level: str
    before: _Unit
    after: _Unit
    kind: str
    source: str
    detail: str
    continues: bool = False


def _unit(code, name, parent_code, *aliases):
    return _Unit(code, (name, *aliases), parent_code)


_BAODING = ('国函〔1994〕133号；02_annual_change_docs_1949_1999/1994.txt#L48；'
            '08_refchain_1999_2026/baoding_event_delivery_20261205_v1/reworked_v2/'
            'BAODING_1994_SEAM_RELATIONS.csv')
_BEIHAI = ('国函〔1994〕137号；02_annual_change_docs_1949_1999/1994.txt#L148；'
           '06_output_gpkg_1949_1999/CURRENT_REVIEWED_1990_2026_INDEX.json#beihai_nonspatial_ledger')
_GULOU = '国函〔2013〕24号；02_annual_change_docs_1949_1999/2013年初省市县行政区划数据.md#L168'
_OLD_SUBURB = _Unit('450511', ('市郊区', '北海市郊区'), '450500', ('450503',))
_YINHAI = _unit('450503', '银海区', '450500')
_HAICHENG = _unit('450502', '海城区', '450500')
_HEPU = _unit('450521', '合浦县', '450500')
_BAODING_CITY = _unit('130600', '保定市', '130000')
_GULOU_DISTRICT = _unit('320106', '鼓楼区', '320100')

_NAMED = (
    _NamedCase(1995, 'county', _unit('130204', '东矿区', '130200'),
               _unit('130204', '古冶区', '130200'), 'RENAME',
               '民行批〔1995〕1号；02_annual_change_docs_1949_1999/1995.txt#L46',
               '东矿区更名为古冶区，原区划码与父级沿用。', True),
    _NamedCase(1998, 'county', _unit('420581', '枝城市', '420500'),
               _unit('420581', '宜都市', '420500'), 'RENAME',
               '民行批〔1998〕21号；08_refchain_1999_2026/T1998_code_standard_evidence_20261205_v1/SOURCE_FINDINGS.json',
               '枝城市更名为宜都市，原区划码与父级沿用。', True),
    _NamedCase(1998, 'county', _unit('530126', '路南彝族自治县', '530100'),
               _unit('530126', '石林彝族自治县', '530100'), 'RENAME',
               '民行批〔1998〕45号；08_refchain_1999_2026/T1998_code_standard_evidence_20261205_v1/SOURCE_FINDINGS.json',
               '路南彝族自治县更名为石林彝族自治县，原区划码与父级沿用。', True),
    _NamedCase(1994, 'prefecture', _unit('132400', '保定地区', '130000'), _BAODING_CITY,
               'MERGER_PREDECESSOR', _BAODING + '#P01', '原保定地区合并组建新的地级保定市。'),
    _NamedCase(1994, 'prefecture', _BAODING_CITY, _BAODING_CITY,
               'MERGER_PREDECESSOR', _BAODING + '#P02', '原地级保定市与原保定地区合并，新市沿用 130600。'),
    *(_NamedCase(1994, 'county', _unit(old_code, name, '132400'), _unit(new_code, name, parent),
                 'CONTINUES_WITH_PARENT_AND_CODE_CHANGE', _BAODING + '#' + record,
                 detail, True)
      for old_code, new_code, name, parent, record, detail in (
          ('132429', '130623', '涞水县', '130600', 'C01', '涞水县续存，换码并改隶新保定市。'),
          ('132401', '139015', '定州市', '139000', 'C02', '定州市续存，元旦快照记录为河北省直辖。'),
          ('132402', '139016', '涿州市', '139000', 'C03', '涿州市续存，元旦快照记录为河北省直辖。'),
          ('132403', '139017', '安国市', '139000', 'C04', '安国市续存，元旦快照记录为河北省直辖。'),
          ('132404', '139018', '高碑店市', '139000', 'C05', '高碑店市续存，元旦快照记录为河北省直辖。'),
      )),
    *(_NamedCase(1994, 'county', _OLD_SUBURB, target, kind, _BEIHAI, detail)
      for target, kind, detail in (
          (_YINHAI, 'REESTABLISHED_AS', '撤销北海市郊区，另设银海区。旧郊区部分辖域分入银海区。'),
          (_HAICHENG, 'PARTIAL_TERRITORY_TRANSFER', '旧郊区涠洲镇及部分村居划入续存的海城区。'),
      )),
    _NamedCase(1994, 'county', _HEPU, _YINHAI, 'PARTIAL_TERRITORY_TRANSFER', _BEIHAI,
               '合浦县福成镇划入银海区，合浦县续存。'),
    _NamedCase(1994, 'county', _HEPU, _unit('450512', '铁山港区', '450500'),
               'PARTIAL_TERRITORY_TRANSFER', _BEIHAI, '合浦县南康镇、营盘镇划入铁山港区，合浦县续存。'),
    _NamedCase(1994, 'county', _HAICHENG, _YINHAI, 'PARTIAL_TERRITORY_TRANSFER', _BEIHAI,
               '海城区三个居委会划入银海区，海城区续存。'),
    _NamedCase(2013, 'county', _GULOU_DISTRICT, _GULOU_DISTRICT,
               'MERGER_PREDECESSOR', _GULOU, '原南京市鼓楼区撤销，与下关区组建新的鼓楼区，沿用 320106。'),
    _NamedCase(2013, 'county', _unit('320107', '下关区', '320100'), _GULOU_DISTRICT,
               'MERGER_PREDECESSOR', _GULOU, '原南京市下关区撤销，与原鼓楼区组建新的鼓楼区。'),
    *(_NamedCase(year, 'county', _unit(code, name, parent), _unit(new_code, new_name, parent),
                 'MERGER_PREDECESSOR', source, f'撤销原{name}，合并组建新的{new_name}。')
      for year, parent, new_code, new_name, predecessors, source in (
          (2010, '110000', '110101', '东城区', (('110101', '东城区'), ('110103', '崇文区')),
           '国函〔2010〕55号；02_annual_change_docs_1949_1999/2010年初省市县行政区划数据.md#L36'),
          (2010, '110000', '110102', '西城区', (('110102', '西城区'), ('110104', '宣武区')),
           '国函〔2010〕55号；02_annual_change_docs_1949_1999/2010年初省市县行政区划数据.md#L37'),
          (2011, '310000', '310101', '黄浦区', (('310101', '黄浦区'), ('310103', '卢湾区')),
           '国函〔2011〕59号；02_annual_change_docs_1949_1999/2011年初省市县行政区划数据.md#L60'),
      )
      for code, name in predecessors),
)


def _text(value):
    return '' if value is None else ''.join(normalize('NFKC', str(value)).split())


def _code(value):
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    value = _text(value)
    return value if len(value) == 6 and value.isascii() and value.isdecimal() and value != '000000' else ''


def _normalize_row(raw):
    year, fid = int(raw['year']), int(raw['fid'])
    level = _LEVEL.get(_text(raw['level']).lower())
    if level is None:
        raise ValueError(f"Unsupported level {raw['level']!r} for {(year, fid)}")
    name = _text(raw.get('name'))
    kind = _text(raw.get('kind'))
    carrier = (
        raw.get('is_carrier') is True or kind in _CARRIER_TYPES
        or name in _CARRIER_TYPES or '非建制' in kind or '覆盖载体' in kind
        or (level == 'prefecture' and kind in {'县', '市辖区', '县级市'})
    )
    if not kind:
        kind = next((suffix for suffix in _FORMAL_TYPES[level] if name.endswith(suffix)), '')
    if level == 'province' and kind == '市':
        kind = '直辖市'
    parent_fid = raw.get('parent_fid')
    return _Row(
        (year, level, fid), _code(raw.get('code')), name, _KIND_ALIASES.get(kind, kind),
        _code(raw.get('parent_code')), None if parent_fid is None else int(parent_fid),
        _code(raw.get('province_code')), _text(raw.get('parent_kind')),
        str(raw['native_key']) if raw.get('native_key') is not None else '',
        carrier, raw.get('starts_entity') is True, raw.get('ends_entity') is True,
    )


def _uuid(*parts):
    return str(uuid5(_NAMESPACE, json.dumps(parts, ensure_ascii=False, separators=(',', ':'))))


def _parent_prefix(row):
    if not row.code:
        return ''
    width = 2 if row.key[1] == 'prefecture' else 4
    return row.code[:width].ljust(6, '0')


def _province_as_parent(row, by_code):
    """Resolve an explicit provincial parent through a real province feature."""
    if row.key[1] != 'county' or not row.province_code or row.code[:2] != row.province_code[:2]:
        return None
    provinces = by_code.get((row.key[0], 'province', row.province_code), ())
    if len(provinces) != 1 or provinces[0].carrier:
        return None
    province = provinces[0]
    province_prefix = row.province_code[:2]
    if row.parent_code == row.province_code:
        return province.key
    if province.kind == '直辖市' and row.parent_code in {'', province_prefix + '0100', province_prefix + '0200'}:
        return province.key
    if row.parent_code == province_prefix + '9000':
        return province.key
    if not row.parent_code and (
        row.parent_kind == '省直辖县级行政区划' or row.code.startswith(province_prefix + '90')
    ):
        return province.key
    return None


def _parents(row, rows, by_code, present):
    """Return resolved parent key, explicit external parent, and diagnostic reason."""
    year, level, _ = row.key
    parent_level = _PARENT[level]
    explicit = row.parent_code
    if row.parent_fid is not None:
        candidate = rows.get((year, parent_level, row.parent_fid))
        if candidate is None or not candidate.code:
            return None, '', 'parent_unresolved'
        if explicit and explicit != candidate.code:
            return None, '', 'parent_conflict'
        if candidate.carrier:
            province = _province_as_parent(row, by_code)
            return (province, '', '') if province is not None else (None, '', 'parent_unresolved')
        if len(by_code[(year, parent_level, candidate.code)]) != 1:
            return None, '', 'parent_ambiguous'
        return candidate.key, '', ''
    code = explicit or _parent_prefix(row)
    matches = by_code.get((year, parent_level, code), ()) if code else ()
    if len(matches) == 1 and not matches[0].carrier:
        return matches[0].key, '', ''
    if not any(not match.carrier for match in matches):
        province = _province_as_parent(row, by_code)
        if province is not None:
            return province, '', ''
    if len(matches) > 1:
        return None, '', 'parent_ambiguous'
    if explicit and (year, parent_level) not in present:
        return None, explicit, ''
    return None, '', 'parent_unresolved'


def _parent_evidence(old, new, parents, accepted):
    if old.key[1] == 'province':
        return '', '同层元旦快照'
    old_key, old_external, old_problem = parents[old.key]
    new_key, new_external, new_problem = parents[new.key]
    if old_problem or new_problem:
        return old_problem or new_problem, '父级要素缺失、冲突或无法唯一绑定。'
    if old_key is not None and new_key is not None:
        edge = accepted.get(new_key)
        if edge is not None and edge.from_key == old_key:
            return '', '父级原生要素也通过相邻元旦身份判断'
    if old_external and old_external == new_external:
        return '', '未载入父级层，两端显式父码一致'
    return 'parent_change', '父级没有相邻续存证据。'


def _named_context(row, unit, parents, rows):
    if row.carrier or row.name not in unit.names:
        return False
    if row.key[1] == 'province':
        return True
    key, _, problem = parents[row.key]
    if key is not None:
        return rows[key].code == unit.parent_code or (key[1] == 'province' and row.parent_code == unit.parent_code)
    # A named approval can corroborate the explicit parent code when that parent
    # has no annual layer, including a direct-ruled county code slot.
    return row.parent_code == unit.parent_code and problem not in {'parent_conflict', 'parent_ambiguous'}


def _select_unit(year, level, unit, rows, by_code, parents):
    possible = [row for code in (unit.code, *unit.alternative_codes)
                for row in by_code.get((year, level, code), ())]
    if len(possible) == 1 and _named_context(possible[0], unit, parents, rows):
        return possible[0]
    return None


def _bind_cases(rows, by_code, parents, present, candidates):
    matches = []
    accepted = {}
    blocked = set()
    for case in _NAMED:
        y, level = case.year, case.level
        if (y, level) not in present or (y + 1, level) not in present:
            continue
        if not case.continues and case.kind != 'PARTIAL_TERRITORY_TRANSFER':
            blocked.update((y + 1, level, code)
                           for unit in (case.before, case.after) for code in (unit.code, *unit.alternative_codes))
        old = _select_unit(y, level, case.before, rows, by_code, parents)
        new = _select_unit(y + 1, level, case.after, rows, by_code, parents)
        if old is None or new is None or (case.continues and (old.kind != new.kind or not new.kind)):
            if old is not None or new is not None:
                candidates.append(Candidate(old.key if old else None, new.key if new else None,
                                            'named_endpoint_unbound', f'{case.before.names[0]} → {case.after.names[0]}。{case.source}'))
            continue
        matches.append((case, old.key, new.key))
        if case.continues:
            accepted[new.key] = Continuation(old.key, case.kind, case.source, 'verified')
    return matches, accepted, blocked


def _research_links(level, groups, parents, accepted, blocked, candidates):
    last_by_code = {}
    last_by_context = {}
    for year, codes in groups:
        context = defaultdict(list)
        for code, current in sorted(codes.items()):
            if not code or len(current) != 1 or current[0].carrier:
                continue
            new = current[0]
            context[(new.name, new.parent_code)].append(new)
            old = last_by_code.get(code)
            if new.key in accepted or old is None:
                continue
            if year != old.key[0] + 1:
                candidates.append(Candidate(old.key, new.key, 'year_gap', '同码重现，中间没有合格的相邻端点。'))
                continue
            if (year, level, code) in blocked or new.starts_entity or old.ends_entity:
                candidates.append(Candidate(old.key, new.key, 'known_identity_break', '具名撤并、撤设或显式建制断点。'))
                continue
            if not new.name or old.name != new.name or not new.kind or old.kind != new.kind:
                candidates.append(Candidate(old.key, new.key, 'name_or_kind_difference', '同码，但正式地名或建制类型缺失或不同。'))
                continue
            reason, detail = _parent_evidence(old, new, parents, accepted)
            if reason:
                candidates.append(Candidate(old.key, new.key, reason, detail))
                continue
            accepted[new.key] = Continuation(old.key, 'adjacent_unique_code_name_kind', detail, 'inferred')
        for label, current in context.items():
            prior = last_by_context.get(label, ())
            if label[0] and len(prior) == len(current) == 1:
                old, new = prior[0], current[0]
                if old.code != new.code and new.key not in accepted:
                    candidates.append(Candidate(old.key, new.key, 'code_changed', '同名及父码仅供查证，尚无区划码变化的身份依据。'))
        last_by_context = context
        for code, current in codes.items():
            if not code:
                continue
            if len(current) == 1 and not current[0].carrier:
                last_by_code[code] = current[0]


def _feature_bindings(rows, previous, previous_native_keys):
    old_ids = previous.identities if isinstance(previous, IdentityResult) else previous or {}
    old_native = previous.native_keys if isinstance(previous, IdentityResult) else previous_native_keys
    old_tokens = old_native or {}
    counts = Counter((key[:2], row.native_key) for key, row in rows.items() if row.native_key)
    tokens = {key: row.native_key for key, row in rows.items()
              if row.native_key and (counts[(key[:2], row.native_key)] == 1
                                     or old_tokens.get(key) == row.native_key)}
    old_keys = {(key[:2], token): key for key, token in old_tokens.items() if token}
    if len(old_keys) != sum(bool(token) for token in old_tokens.values()):
        raise ValueError('Previous registration has multiple addresses for a native key')
    feature_ids = {}
    registered = {}
    used = set()
    for key, row in rows.items():
        token = tokens.get(key)
        old_key = old_keys.get((key[:2], token), key)
        old = old_ids.get(old_key)
        if old_native is not None and old_key == key:
            old_token = old_native.get(key)
            if old_token and old_token != token:
                old = None
        if old is None:
            binding = ('native', token) if token else ('fid', key[2])
            feature_id = _uuid('feature', *key[:2], *binding)
        else:
            registered[key] = old.entity_id
            feature_id = old.feature_id
        if feature_id in used:
            raise ValueError(f'Duplicate registered feature_id for {key}: {feature_id}')
        used.add(feature_id)
        feature_ids[key] = feature_id
    return feature_ids, registered, tokens


def _register(rows, accepted, feature_ids, registered, candidates):
    following = {edge.from_key: key for key, edge in accepted.items()}
    if len(following) != len(accepted):
        raise ValueError('Continuity must have at most one successor per native feature')
    segments = []
    for start in rows:
        if start in accepted:
            continue
        chain = []
        prior_id = None
        key = start
        while key is not None:
            known = registered.get(key)
            if prior_id and known and prior_id != known:
                segments.append((chain, prior_id))
                candidates.append(Candidate(chain[-1], key, 'publication_id_conflict',
                                            f'保留已经发布的两套 ID {prior_id} 和 {known}，候选续存需审查。'))
                chain = []
            if known:
                prior_id = known
            chain.append(key)
            key = following.get(key)
        segments.append((chain, prior_id))

    # A correction may split one published ID. Retain it wherever the largest
    # number of already published bindings stays valid, with a chronological tie.
    retained = {}
    for index, (chain, prior_id) in enumerate(segments):
        if prior_id is None:
            continue
        count = sum(key in registered for key in chain)
        current = retained.get(prior_id)
        if current is None or count > current[1]:
            retained[prior_id] = index, count

    identities = {}
    revisions = []
    for index, (chain, prior_id) in enumerate(segments):
        if prior_id is not None and retained[prior_id][0] == index:
            entity_id = prior_id
        else:
            entity_id = _uuid('entity', feature_ids[chain[0]])
            if entity_id in retained:
                entity_id = _uuid('entity-revision', feature_ids[chain[0]], prior_id)
        for key in chain:
            identities[key] = Identity(entity_id, feature_ids[key])
            if key in registered and registered[key] != entity_id:
                revisions.append(Revision(key, registered[key], entity_id, 'published_entity_split'))
    return identities, tuple(revisions)


def build_identities(
    rows: Iterable[Mapping], *, previous: IdentityResult | Mapping[Key, Identity] | None = None,
    previous_native_keys: Mapping[Key, str] | None = None,
) -> IdentityResult:
    """Build annual feature IDs, conservative identities and verified lineage."""
    native = {}
    by_code = defaultdict(list)
    for raw in rows:
        row = _normalize_row(raw)
        if row.key in native:
            raise ValueError(f'Duplicate native feature address: {row.key}')
        native[row.key] = row
        by_code[(*row.key[:2], row.code)].append(row)
    native = dict(sorted(native.items()))
    groups = defaultdict(dict)
    for (year, level, code), values in by_code.items():
        groups[(year, level)][code] = values
    candidates = []
    for key, row in native.items():
        if row.carrier:
            candidates.append(Candidate(None, key, 'coverage_carrier', '覆盖载体仅分配年度要素身份。'))
        elif not row.code:
            candidates.append(Candidate(None, key, 'missing_code', '缺少可用的本级六位行政码。'))
        elif len(by_code[(*key[:2], row.code)]) != 1:
            candidates.append(Candidate(None, key, 'duplicate_code', '本层同年行政码重复，缺少唯一绑定。'))
    parents = {key: _parents(row, native, by_code, groups) for key, row in native.items() if key[1] in _PARENT}
    matches, accepted, blocked = _bind_cases(native, by_code, parents, groups, candidates)
    for level in LEVELS:
        years = sorted((year, codes) for (year, layer), codes in groups.items() if layer == level)
        _research_links(level, years, parents, accepted, blocked, candidates)
    feature_ids, registered, tokens = _feature_bindings(native, previous, previous_native_keys)
    identities, revisions = _register(native, accepted, feature_ids, registered, candidates)
    relations = tuple(sorted(
        (Relation(case.kind, old, new, identities[old].entity_id, identities[new].entity_id, case.source, case.detail)
         for case, old, new in matches),
        key=lambda relation: (relation.from_key, relation.to_key, relation.kind),
    ))
    continuations = {key: edge for key, edge in accepted.items()
                     if identities[edge.from_key].entity_id == identities[key].entity_id}
    candidates = tuple(sorted(set(candidates), key=lambda item: (
        item.to_key or (0, '', 0), item.from_key or (0, '', 0), item.reason, item.detail,
    )))
    return IdentityResult(identities, relations, candidates, continuations, revisions, tokens)
