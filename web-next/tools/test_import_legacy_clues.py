import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from import_legacy_clues import MANIFEST_SCHEMA, validate_manifest

SCRIPT = Path(__file__).resolve().parent / 'import_legacy_clues.py'


def manifest_payload():
    # Fully synthetic fixture: no real names, contacts, IPs or comment data.
    return {
        'schema': MANIFEST_SCHEMA,
        'reviewed': True,
        'items': [
            {
                'sourceKey': 'legacy:syn-parent',
                'sourceUrl': 'https://example.invalid/article/1',
                'body': '合成公开正文一',
                'author': '合成署名甲',
                'time': '2024-01-01 10:00',
                'source': '合成来源',
            },
            {
                'sourceKey': 'legacy:syn-child',
                'sourceUrl': 'https://example.invalid/article/1',
                'parentSourceKey': 'legacy:syn-parent',
                'body': '合成公开回复二',
                'author': '合成署名乙',
                'time': '2024-01-01 10:05',
                'source': '合成来源',
            },
        ],
    }


class LegacyClueImportTests(unittest.TestCase):
    def run_cli(self, manifest, db_path):
        manifest_path = db_path.parent / 'manifest.json'
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding='utf-8')
        return subprocess.run(
            [sys.executable, '-I', str(SCRIPT), '--manifest', str(manifest_path), '--db', str(db_path)],
            capture_output=True,
            text=True,
            encoding='utf-8',
        )

    def test_whitelist_import_is_idempotent_and_keeps_parent_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / 'clues.sqlite'
            payload = manifest_payload()

            first = self.run_cli(payload, db_path)
            self.assertEqual(first.returncode, 0, first.stderr)
            first_result = json.loads(first.stdout)
            self.assertEqual(first_result['inserted'], 2)
            self.assertEqual(first_result['unchanged'], 0)
            self.assertEqual(first_result['conflicts'], [])

            conn = sqlite3.connect(str(db_path))
            try:
                before = conn.execute(
                    'SELECT source_key,created_at,published_at FROM public_clues ORDER BY id'
                ).fetchall()
            finally:
                conn.close()

            second = self.run_cli(payload, db_path)
            self.assertEqual(second.returncode, 0, second.stderr)
            second_result = json.loads(second.stdout)
            self.assertEqual(second_result['inserted'], 0)
            self.assertEqual(second_result['unchanged'], 2)
            self.assertEqual(second_result['conflicts'], [])

            conn = sqlite3.connect(str(db_path))
            conn.row_factory = sqlite3.Row
            try:
                rows = conn.execute(
                    """SELECT source_key,source_url,parent_source_key,kind,body,author,
                              public_time,source,status,created_at,published_at FROM public_clues ORDER BY id"""
                ).fetchall()
            finally:
                conn.close()
            self.assertEqual(len(rows), 2)
            self.assertEqual(
                [(r['source_key'], r['created_at'], r['published_at']) for r in rows],
                before,
                'byte-identical legacy rows must stay unchanged on repeat import',
            )
            parent, child = rows
            self.assertEqual(parent['source_key'], 'legacy:syn-parent')
            self.assertEqual(parent['source_url'], 'https://example.invalid/article/1')
            self.assertEqual(parent['parent_source_key'], None)
            self.assertEqual(parent['body'], '合成公开正文一')
            self.assertEqual(parent['author'], '合成署名甲')
            self.assertEqual(parent['public_time'], '2024-01-01 10:00')
            self.assertEqual(parent['source'], '合成来源')
            self.assertEqual(parent['kind'], 'legacy')
            self.assertEqual(parent['status'], 'accepted')
            self.assertEqual(child['source_key'], 'legacy:syn-child')
            self.assertEqual(child['source_url'], 'https://example.invalid/article/1')
            self.assertEqual(child['parent_source_key'], 'legacy:syn-parent')
            self.assertEqual(child['body'], '合成公开回复二')

    def test_source_key_prefix_must_be_legacy_and_not_clue(self):
        url = '/pages/synthetic/'
        for bad in (
            {'sourceKey': 'clue:1', 'body': '合成正文', 'sourceUrl': url},
            {'sourceKey': 'other:1', 'body': '合成正文', 'sourceUrl': url},
            {'sourceKey': 'legacy:', 'body': '合成正文', 'sourceUrl': url},
            {'sourceKey': 'legacy:syn-parent', 'parentSourceKey': 'clue:1', 'body': '合成正文', 'sourceUrl': url},
            {'sourceKey': 'legacy:syn-parent', 'parentSourceKey': 'legacy:', 'body': '合成正文', 'sourceUrl': url},
            {'sourceKey': 'legacy:syn-parent', 'parentSourceKey': 'legacy:syn-parent', 'body': '合成正文', 'sourceUrl': url},
        ):
            with self.subTest(item=bad):
                data = {'schema': MANIFEST_SCHEMA, 'reviewed': True, 'items': [bad]}
                with self.assertRaises(ValueError):
                    validate_manifest(data)

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'clues.sqlite'
            bad = manifest_payload()
            bad['items'][0]['sourceKey'] = 'clue:1'
            result = self.run_cli(bad, db_path)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(db_path.exists(), 'clue: sourceKey must not occupy new clue keys')

    def test_manifest_requires_original_source_url(self):
        bad = {
            'schema': MANIFEST_SCHEMA,
            'reviewed': True,
            'items': [{'sourceKey': 'legacy:syn-no-url', 'body': '合成正文'}],
        }
        with self.assertRaises(ValueError):
            validate_manifest(bad)
        bad_empty = {
            'schema': MANIFEST_SCHEMA,
            'reviewed': True,
            'items': [{'sourceKey': 'legacy:syn-no-url', 'body': '合成正文', 'sourceUrl': '  '}],
        }
        with self.assertRaises(ValueError):
            validate_manifest(bad_empty)

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'clues.sqlite'
            result = self.run_cli(bad, db_path)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(db_path.exists(), 'legacy import without sourceUrl must be rejected')

    def test_raw_twikoo_metadata_and_attachments_are_rejected(self):
        url = '/pages/synthetic/'
        bad_items = [
            {'sourceKey': 'legacy:x', 'body': '合成正文', 'sourceUrl': url, 'mail': 'not-allowed@example.invalid'},
            {'sourceKey': 'legacy:x', 'body': '合成正文', 'sourceUrl': url, 'avatar': 'https://example.invalid/a.png'},
            {'sourceKey': 'legacy:x', 'body': '合成正文', 'sourceUrl': url, 'attachments': [{'url': 'https://example.invalid/a'}]},
            {'sourceKey': 'legacy:x', 'body': '合成正文', 'sourceUrl': url, 'comment': {'nested': True}},
        ]
        for item in bad_items:
            with self.subTest(keys=sorted(item)):
                data = {'schema': MANIFEST_SCHEMA, 'reviewed': True, 'items': [item]}
                with self.assertRaises(ValueError):
                    validate_manifest(data)

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'clues.sqlite'
            bad = manifest_payload()
            bad['items'][0]['ip'] = '192.0.2.1'
            result = self.run_cli(bad, db_path)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(db_path.exists(), 'invalid manifest must not create/write the database')

            bad_review = manifest_payload()
            bad_review['reviewed'] = False
            result = self.run_cli(bad_review, db_path)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(db_path.exists())

    def test_duplicate_source_conflict_is_atomic(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'clues.sqlite'
            payload = manifest_payload()
            first = self.run_cli(payload, db_path)
            self.assertEqual(first.returncode, 0, first.stderr)

            changed = manifest_payload()
            changed['items'][0]['body'] = '合成公开正文已变化'
            conflict = self.run_cli(changed, db_path)
            self.assertNotEqual(conflict.returncode, 0)
            result = json.loads(conflict.stdout)
            self.assertEqual(result['conflicts'], ['legacy:syn-parent'])
            self.assertEqual(result['inserted'], 0)

            conn = sqlite3.connect(str(db_path))
            try:
                count = conn.execute('SELECT count(*) FROM public_clues').fetchone()[0]
                body = conn.execute(
                    "SELECT body FROM public_clues WHERE source_key='legacy:syn-parent'"
                ).fetchone()[0]
            finally:
                conn.close()
            self.assertEqual(count, 2)
            self.assertEqual(body, '合成公开正文一')

            duplicate = manifest_payload()
            duplicate['items'].append(dict(duplicate['items'][0]))
            with self.assertRaises(ValueError):
                validate_manifest(duplicate)


if __name__ == '__main__':
    unittest.main()
