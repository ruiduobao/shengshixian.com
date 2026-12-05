"""Single-process identity checks, optionally against the reviewed native 111 layers."""

import argparse
from collections import Counter
from contextlib import closing
from dataclasses import asdict
import hashlib
import json
from os.path import relpath
from pathlib import Path, PurePosixPath, PureWindowsPath
import sqlite3
import sys
import unittest
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from identity import build_identities


def row(year, fid, code, name, parent='130100', level='county', **extras):
    return dict(year=year, level=level, fid=fid, code=code, name=name, parent_code=parent, **extras)


def key(item):
    return item['year'], item['level'], item['fid']


def identity(result, item):
    return result.identities[key(item)]


class IdentityChecks(unittest.TestCase):
    def test_stable_county_with_parent_and_changed_geometry(self):
        data = [
            row(1998, 1, '130000', '河北省', None, 'province'),
            row(1999, 9, '130000', '河北省', None, 'province'),
            row(1998, 6, '130100', '石家庄市', '130000', 'prefecture'),
            row(1999, 3, '130100', '石家庄市', '130000', 'prefecture'),
            row(1998, 8, '130131', '平山县', parent_fid=6, geom=b'first'),
            row(1999, 1, '130131', '平山县', parent_fid=3, geom=b'second'),
        ]
        result = build_identities(iter(data))
        first, second = [identity(result, item) for item in data[-2:]]
        self.assertEqual(first.entity_id, second.entity_id)
        self.assertNotEqual(first.feature_id, second.feature_id)
        self.assertEqual(UUID(first.feature_id).version, 5)
        self.assertEqual(result.continuations[key(data[-1])].evidence_status, 'inferred')
        self.assertEqual(result, build_identities(reversed(data)))

    def test_named_renames(self):
        for y, code, before, after, parent, source in (
            (1995, '130204', '东矿区', '古冶区', '130200', '民行批〔1995〕1号'),
            (1998, '420581', '枝城市', '宜都市', '420500', '民行批〔1998〕21号'),
            (1998, '530126', '路南彝族自治县', '石林彝族自治县', '530100', '民行批〔1998〕45号'),
        ):
            with self.subTest(code=code):
                data = [row(y, 1, code, before, parent), row(y + 1, 90, code, after, parent)]
                result = build_identities(data)
                self.assertEqual(len(result.relations), 1)
                relation = result.relations[0]
                self.assertEqual(relation.kind, 'RENAME')
                self.assertEqual(relation.evidence_status, 'verified')
                self.assertIn(source, relation.source)
                self.assertEqual(relation.from_entity_id, relation.to_entity_id)
                wrong_parent = [dict(item, parent_code='110100') for item in data]
                result = build_identities(wrong_parent)
                self.assertFalse(result.relations)
                self.assertNotEqual(*(identity(result, item).entity_id for item in wrong_parent))

    def test_homonyms_different_places_and_nanjing_reestablishment(self):
        data = [
            row(2013, 3, '320106', '鼓楼区', '320100'), row(2014, 10, '320106', '鼓楼区', '320100'),
            row(2013, 9, '320107', '下关区', '320100'),
            row(2013, 5, '350102', '鼓楼区', '350100'), row(2014, 3, '350102', '鼓楼区', '350100'),
        ]
        result = build_identities(data)
        ids = [identity(result, item).entity_id for item in data]
        self.assertEqual(len(set(ids)), 4)
        self.assertNotEqual(ids[0], ids[1])
        self.assertEqual(ids[3], ids[4])
        self.assertEqual({rel.from_entity_id for rel in result.relations}, {ids[0], ids[2]})
        self.assertEqual({rel.to_entity_id for rel in result.relations}, {ids[1]})

    def test_same_code_reestablished_beihai_and_partial_transfer(self):
        data = [
            row(1994, 1, '450503', '市郊区', '450500'), row(1995, 1, '450503', '银海区', '450500'),
            row(1995, 2, '450512', '铁山港区', '450500'),
            row(1994, 7, '450502', '海城区', '450500'), row(1995, 3, '450502', '海城区', '450500'),
            row(1994, 9, '450521', '合浦县', '450500'), row(1995, 4, '450521', '合浦县', '450500'),
        ]
        result = build_identities(data)
        ids = [identity(result, item).entity_id for item in data]
        self.assertNotEqual(ids[0], ids[1])
        self.assertEqual(ids[3], ids[4])
        self.assertEqual(ids[5], ids[6])
        self.assertEqual(Counter(rel.kind for rel in result.relations), {
            'REESTABLISHED_AS': 1, 'PARTIAL_TERRITORY_TRANSFER': 4,
        })
        self.assertTrue(all('国函〔1994〕137号' in rel.source for rel in result.relations))
        absent = build_identities(data[1:])
        self.assertFalse(any(rel.kind == 'REESTABLISHED_AS' for rel in absent.relations))
        self.assertTrue(any(c.reason == 'named_endpoint_unbound' and c.to_key == key(data[1])
                            for c in absent.candidates))
        wrong = [dict(data[0], name='银海区'), *data[1:]]
        conservative = build_identities(wrong)
        self.assertNotEqual(identity(conservative, wrong[0]).entity_id, identity(conservative, wrong[1]).entity_id)

    def test_baoding_prefecture_merger_and_county_continuity(self):
        data = [
            row(1994, 1, '132400', '保定地区', '130000', 'prefecture'),
            row(1994, 2, '130600', '保定市', '130000', 'prefecture'),
            row(1995, 2, '130600', '保定市', '130000', 'prefecture'),
            row(1994, 4, '132429', '涞水县', '132400'), row(1995, 5, '130623', '涞水县', '130600'),
            row(1994, 5, '132401', '定州市', '132400'), row(1995, 4, '139015', '定州市', '139000'),
        ]
        result = build_identities(data)
        ids = [identity(result, item).entity_id for item in data]
        self.assertEqual(len(set(ids[:3])), 3)
        self.assertEqual(ids[3], ids[4])
        self.assertEqual(ids[5], ids[6])
        self.assertEqual(Counter(rel.kind for rel in result.relations), {
            'MERGER_PREDECESSOR': 2, 'CONTINUES_WITH_PARENT_AND_CODE_CHANGE': 2,
        })
        self.assertTrue(all('BAODING_1994_SEAM_RELATIONS.csv' in rel.source for rel in result.relations))

    def test_duplicate_missing_and_carrier(self):
        data = [
            row(2000, 1, '130131', '平山县'), row(2000, 2, '130131', '平山县'),
            row(2001, 1, '130131', '平山县'),
            row(2000, 3, None, '无代码县'), row(2001, 3, '0', '无代码县'),
            row(2000, 5, '130103', '覆盖区', kind='不统计'), row(2001, 5, '130103', '覆盖区', is_carrier=True),
        ]
        result = build_identities(data)
        self.assertEqual(len({item.entity_id for item in result.identities.values()}), len(data))
        self.assertEqual(set(c.reason for c in result.candidates), {'duplicate_code', 'missing_code', 'coverage_carrier'})

    def test_year_gap_parent_change_and_absent_parent_proof(self):
        data = [
            row(2000, 1, '130131', '平山县'), row(2002, 1, '130131', '平山县'),
            row(2003, 1, '130131', '平山县', '130200'), row(2004, 1, '130131', '平山县', None),
            row(2005, 1, '130131', '平山县', None),
        ]
        result = build_identities(data)
        self.assertEqual(len({item.entity_id for item in result.identities.values()}), len(data))
        self.assertEqual({c.reason for c in result.candidates}, {'year_gap', 'parent_change', 'parent_unresolved'})

    def test_added_earlier_year_and_conflicting_published_branches(self):
        data = [row(y, 1, '130131', '平山县') for y in range(1999, 2004)]
        earlier = build_identities(data[1:2])
        after = build_identities(data[:2], previous=earlier)
        self.assertEqual(identity(after, data[0]).entity_id, identity(earlier, data[1]).entity_id)
        missing = build_identities(data[1::2])
        repaired = build_identities(data, previous=missing.identities)
        for item in data[1::2]:
            self.assertEqual(identity(repaired, item), identity(missing, item))
        self.assertTrue(any(c.reason == 'publication_id_conflict' for c in repaired.candidates))
        self.assertFalse(repaired.revisions)
        self.assertEqual(repaired, build_identities(reversed(data), previous=missing.identities))

    def test_real_province_parent_bypasses_direct_coverage_slots(self):
        data = [
            row(1998, 1, '110000', '北京市', None, 'province', kind='直辖市'),
            row(1999, 2, '110000', '北京市', None, 'province', kind='直辖市'),
            row(1998, 4, '110100', '市辖区', '110000', 'prefecture', kind='市辖区'),
            row(1998, 3, '110108', '海淀区', '110100', province_code='110000', parent_fid=4),
            row(1999, 5, '110108', '海淀区', '0', province_code='110000'),
        ]
        result = build_identities(data)
        self.assertEqual(identity(result, data[-2]).entity_id, identity(result, data[-1]).entity_id)
        self.assertTrue(any(c.reason == 'coverage_carrier' and c.to_key == key(data[2])
                            for c in result.candidates))
        conflicting = [*data[:-1], dict(data[-1], province_code='120000')]
        result = build_identities(conflicting)
        self.assertNotEqual(identity(result, conflicting[-2]).entity_id, identity(result, conflicting[-1]).entity_id)

    def test_beihai_aliases_are_alternatives_not_two_predecessors(self):
        data = [row(1994, 1, '450503', '市郊区', '450500'),
                row(1994, 2, '450511', '北海市郊区', '450500'),
                row(1995, 1, '450503', '银海区', '450500')]
        result = build_identities(data)
        self.assertFalse(result.relations)
        self.assertTrue(any(c.reason == 'named_endpoint_unbound' for c in result.candidates))
        self.assertEqual(len({ident.entity_id for ident in result.identities.values()}), 3)

    def test_positive_protection_and_published_split(self):
        original = [row(y, 1, '130131', '平山县') for y in range(1999, 2002)]
        published = build_identities(original)
        correction = [original[0], dict(original[1], starts_entity=True), original[2]]
        repaired = build_identities(correction, previous=published)
        previous_id = identity(published, original[0]).entity_id
        self.assertNotEqual(identity(repaired, correction[0]).entity_id, previous_id)
        self.assertEqual(identity(repaired, correction[1]).entity_id, previous_id)
        self.assertEqual(identity(repaired, correction[2]).entity_id, previous_id)
        self.assertEqual(len(repaired.revisions), 1)
        self.assertEqual(repaired.revisions[0].key, key(correction[0]))
        for item in correction:
            self.assertEqual(identity(repaired, item).feature_id, identity(published, item).feature_id)

    def test_explicit_native_key_preserves_feature_after_renumbering(self):
        original = [row(1999, 10, '130131', '平山县', native_key='record-a')]
        published = build_identities(original)
        renumbered = [row(1999, 1, '130131', '平山县', native_key='record-a'),
                      row(1999, 10, '130132', '元氏县', native_key='record-b')]
        repaired = build_identities(renumbered, previous=published.identities,
                                    previous_native_keys=published.native_keys)
        self.assertEqual(repaired, build_identities(renumbered, previous=published))
        self.assertEqual(identity(repaired, renumbered[0]), identity(published, original[0]))
        self.assertNotEqual(identity(repaired, renumbered[0]), identity(repaired, renumbered[1]))
        duplicate = [original[0], dict(renumbered[1], fid=11, native_key='record-a')]
        protected = build_identities(duplicate, previous=published)
        self.assertEqual(identity(protected, duplicate[0]), identity(published, original[0]))
        self.assertNotEqual(identity(protected, duplicate[0]), identity(protected, duplicate[1]))

    def test_mirror_paths_rebase_the_old_windows_root(self):
        index = Path(__file__).parent / 'CURRENT_REVIEWED_1990_2026_INDEX.json'
        mirror = index.parent / 'mirror'
        legacy_drive = PureWindowsPath('Z' + ':' + '\\')
        old = legacy_drive / 'archive' / 'project' / '06_output_gpkg_1949_1999' / '1995' / 'T1995_county.gpkg'
        expected = mirror / '1995' / 'T1995_county.gpkg'
        self.assertEqual(native_layer_path(index, str(old), mirror), expected)
        self.assertEqual(native_layer_path(index, '1995/T1995_county.gpkg', mirror), expected)
        outside = legacy_drive / 'unrelated' / 'T1995_county.gpkg'
        with self.assertRaises(ValueError):
            native_layer_path(index, str(outside), mirror)


def native_layer_path(index_path, source, native_root):
    """Rebase an indexed source onto a mirror of the 06 output directory."""
    portable = PurePosixPath(source.replace('\\', '/'))
    marker = '06_output_gpkg_1949_1999'
    if marker in portable.parts:
        suffix = portable.parts[portable.parts.index(marker) + 1:]
        if native_root is not None:
            return native_root.joinpath(*suffix)
        nearby = index_path.parent.joinpath(*suffix)
        if nearby.is_file():
            return nearby
    elif native_root is not None:
        if portable.is_absolute() or PureWindowsPath(source).is_absolute():
            raise ValueError(f'Canonical path is outside the 06 mirror: {source}')
        return native_root.joinpath(*portable.parts)
    path = Path(source)
    if path.is_absolute() or PureWindowsPath(source).is_absolute():
        return path
    return index_path.parent.joinpath(*portable.parts)


def native_rows(index_path, native_root):
    with Path(index_path).open(encoding='utf-8-sig') as handle:
        snapshots = json.load(handle)['years']
    for snapshot in snapshots:
        for layer in snapshot['layers']:
            binding = layer['canonical_output_binding']
            layer_name = binding['layer'].replace('"', '""')
            level = layer['level']
            columns = {'province': ('省级码', '省', '省类型', None, None),
                       'prefecture': ('区划码', '地名', '地级类', '省级码', '省级类'),
                       'county': ('区划码', '地名', '县级类', '地级码', '地级类')}[level]
            fields = ', '.join(f'"{field}"' if field else 'NULL' for field in columns)
            uri = native_layer_path(index_path, binding['path'], native_root).resolve().as_uri() + '?mode=ro&immutable=1'
            with closing(sqlite3.connect(uri, uri=True)) as connection:
                available = {column[1] for column in connection.execute(f'PRAGMA table_info("{layer_name}")')}
                key_columns = [column for column in ('R6_PSEUDO_KEY', 'pseudo_key', 'rc_key') if column in available]
                selected_keys = ''.join(f', "{column}"' for column in key_columns)
                cursor = connection.execute(
                    f'SELECT fid, {fields}, "省级码"{selected_keys} FROM "{layer_name}" ORDER BY fid'
                )
                count = 0
                for fid, code, name, kind, parent, parent_kind, province, *keys in cursor:
                    count += 1
                    yield row(snapshot['year'], fid, code, name, parent, level, kind=kind,
                              province_code=province, parent_kind=parent_kind,
                              native_key=next((value for value in keys if value), None))
                assert count == binding['stored_count'], (snapshot['year'], level, count, binding['stored_count'])


def check_actual(index_path, native_root):
    data = list(native_rows(index_path, native_root))
    result = build_identities(data)
    assert len(result.identities) == len(data)
    assert len({item.feature_id for item in result.identities.values()}) == len(data)
    assert len({(key[0], key[1], item.entity_id) for key, item in result.identities.items()}) == len(data)
    assert result == build_identities(reversed(data), previous=result)
    by_key = {key(item): item for item in data}
    print('Native layers:', len({key(item)[:2] for item in data}), 'features:', len(data),
          'entities:', len({item.entity_id for item in result.identities.values()}))
    print('Continuity:', dict(Counter(edge.evidence_status for edge in result.continuations.values())))
    print('Candidates:', dict(Counter(item.reason for item in result.candidates)))
    print('Named lineage:', dict(Counter(item.kind for item in result.relations)))
    for relation in result.relations:
        before, after = by_key[relation.from_key], by_key[relation.to_key]
        print(relation.kind, (before['year'], before['code'], before['name']),
              (after['year'], after['code'], after['name']))
    assert Counter(rel.kind for rel in result.relations) == {
        'RENAME': 3, 'MERGER_PREDECESSOR': 10,
        'CONTINUES_WITH_PARENT_AND_CODE_CHANGE': 5, 'PARTIAL_TERRITORY_TRANSFER': 3,
    }
    assert all(rel.from_entity_id != rel.to_entity_id for rel in result.relations
               if rel.kind == 'MERGER_PREDECESSOR')
    ping = [item for item in data if item['level'] == 'county' and str(item['code']) == '130131'
            and item['name'] == '平山县']
    assert [item['year'] for item in ping] == list(range(1994, 2027))
    assert len({identity(result, item).entity_id for item in ping}) == 1
    haidian = [item for item in data if item['level'] == 'county' and str(item['code']) == '110108'
               and item['name'] == '海淀区']
    assert [item['year'] for item in haidian] == list(range(1990, 2027))
    assert len({identity(result, item).entity_id for item in haidian}) == 1
    summary = {
        'layers': len({key(item)[:2] for item in data}),
        'features': len(result.identities),
        'native_key_bindings': len(result.native_keys),
        'entity_ids': len({item.entity_id for item in result.identities.values()}),
        'continuations': dict(Counter(edge.evidence_status for edge in result.continuations.values())),
        'candidates': dict(Counter(item.reason for item in result.candidates)),
        'relations': [asdict(relation) for relation in result.relations],
        'reverse_order_with_registry_identical': True,
        'stable_runs': {'110108': [1990, 2026], '130131': [1994, 2026]},
    }
    return summary, result


def check_core(db_path, identity_sha, expected):
    uri = db_path.resolve().as_uri() + '?mode=ro&immutable=1'
    with closing(sqlite3.connect(uri, uri=True)) as db:
        digest_field = '_'.join(('identity', 'source', 'sha256'))
        stored_sha = db.execute('SELECT value FROM metadata WHERE name=?', (digest_field,)).fetchone()[0]
        assert stored_sha == identity_sha, ('core identity.py SHA', stored_sha, identity_sha)
        stored_bindings = list(db.execute(
            'SELECT o.year, o.level, o.source_fid, o.entity_id, o.feature_id, i.identity_binding '
            'FROM observation o JOIN feature_identity i USING(feature_id)'
        ))
        assert len(stored_bindings) == len(expected.identities)
        for year, level, fid, entity_id, feature_id, native_key in stored_bindings:
            address = year, level, fid
            assert expected.identities[address] == (entity_id, feature_id), address
            assert expected.native_keys.get(address) == native_key, address
        assert {item[0] for item in db.execute('SELECT entity_id FROM entity')} == {
            item.entity_id for item in expected.identities.values()
        }
        stored_relations = set(db.execute(
            'SELECT kind, from_feature_id, to_feature_id, from_entity_id, to_entity_id, '
            'source, detail, evidence_status FROM identity_relation'
        ))
        assert stored_relations == {
            (relation.kind, expected.identities[relation.from_key].feature_id,
             expected.identities[relation.to_key].feature_id, relation.from_entity_id,
             relation.to_entity_id, relation.source, relation.detail, relation.evidence_status)
            for relation in expected.relations
        }
        stored_candidates = Counter(json.dumps(json.loads(value), sort_keys=True) for (value,) in db.execute(
            'SELECT candidate_json FROM identity_candidate'
        ))
        assert stored_candidates == Counter(json.dumps(asdict(item), sort_keys=True) for item in expected.candidates)
        stored_continuations = set(db.execute(
            'SELECT to_feature_id, from_feature_id, reason, detail, evidence_status FROM identity_continuation'
        ))
        assert stored_continuations == {
            (expected.identities[address].feature_id, expected.identities[edge.from_key].feature_id,
             edge.reason, edge.detail, edge.evidence_status)
            for address, edge in expected.continuations.items()
        }
        assert db.execute('SELECT count(*) FROM identity_revision').fetchone()[0] == 0
    return {
        'features': len(stored_bindings), 'native_key_bindings': len(expected.native_keys),
        'entity_ids': len({item.entity_id for item in expected.identities.values()}),
        'relations': len(stored_relations), 'candidates': stored_candidates.total(),
        'continuations': dict(Counter(edge.evidence_status for edge in expected.continuations.values())),
        'identity_revisions': 0, 'registration_and_evidence_rows_match': True,
    }


def receipt_path(path, root):
    try:
        return Path(relpath(path, root)).as_posix()
    except ValueError:  # Windows paths on different drives have no relative form.
        return path.resolve().as_posix()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--native-index', type=Path)
    parser.add_argument('--native-root', type=Path, help='Directory containing the mirrored year subdirectories')
    parser.add_argument('--core-db', type=Path)
    parser.add_argument('--receipt', type=Path)
    args = parser.parse_args()
    if (args.native_root or args.core_db or args.receipt) and not args.native_index:
        parser.error('--native-root, --core-db and --receipt require --native-index')
    checks = unittest.defaultTestLoader.loadTestsFromTestCase(IdentityChecks)
    run = unittest.TextTestRunner(verbosity=2).run(checks)
    if not run.wasSuccessful():
        sys.exit(1)
    if args.native_index:
        root = Path(__file__).resolve().parents[1]
        source_sha = hashlib.sha256((root / 'src/identity.py').read_bytes()).hexdigest()
        native, expected = check_actual(args.native_index, args.native_root)
        report = {
            'identity_module': 'src/identity.py', 'identity_sha256': source_sha,
            'native_index': receipt_path(args.native_index, root),
            'native_index_sha256': hashlib.sha256(args.native_index.read_bytes()).hexdigest(),
            'regression_tests_passed': run.testsRun,
            'native': native,
        }
        if args.native_root:
            report['native_root'] = receipt_path(args.native_root, root)
        if args.core_db:
            report['core_db'] = receipt_path(args.core_db, root)
            report['core'] = check_core(args.core_db, source_sha, expected)
            print('Persisted core:', report['core'])
        if args.receipt:
            args.receipt.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
