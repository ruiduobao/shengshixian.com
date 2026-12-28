"""验证网页路由与公开接口定义不会掩盖真实的私有文件。"""
import contextlib
import importlib.util
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


QA = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('release_guard', QA / 'release_guard.py')
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


class ReleaseGuardTest(unittest.TestCase):
    def scan(self, files):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, content in files.items():
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
            with patch.object(guard, 'DIST', root), contextlib.redirect_stdout(io.StringIO()):
                return guard.main()

    def test_public_schema_and_annual_preload(self):
        schema = (QA.parent / 'public' / guard.EDITOR_SCHEMA).read_bytes()
        self.assertEqual(self.scan({guard.EDITOR_SCHEMA: schema,
                                    'assets/index-test.js': b'const u="/home/map/2026.json"'}), 0)
        self.assertEqual(self.scan({guard.EDITOR_SCHEMA: schema + b' '}), 1)
        self.assertEqual(self.scan({'proposal-editor.schema.json': schema}), 1)

    def test_private_files_and_proposal_content(self):
        for name in ('api/proposals.json', '.env', 'users.sqlite', 'private-key.txt'):
            with self.subTest(name=name):
                self.assertEqual(self.scan({name: b'{}'}), 1)
        self.assertEqual(self.scan({guard.EDITOR_SCHEMA: b'{"proposals":[{}]}'}), 1)
        self.assertEqual(self.scan({'data.json': b'{"proposals":[{}]}'}), 1)

    def test_path_in_same_chunk_still_fails(self):
        for segment in (b'/home/alice/data', b'/home/map/file', b'/home/map/2026.json/key',
                        b'/home/map/2031.json', b'/Users/user/data', b'C:/Users/user/data'):
            with self.subTest(segment=segment):
                content = b'const a="/home/map/1966.json", b="' + segment + b'"'
                self.assertEqual(self.scan({'assets/index-X.js': content}), 1)
        self.assertEqual(self.scan({'sample.json': b'"/home/map/1966.json"'}), 1)


if __name__ == '__main__':
    unittest.main()
