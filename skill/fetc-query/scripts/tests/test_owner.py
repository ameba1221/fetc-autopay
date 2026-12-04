import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import fetc_owner as owner

FAKE = 'A123456789'


class OwnerFileTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / 'cfg' / 'owner.json'

    def test_save_then_load_with_private_permissions(self):
        owner.save_owner_cin(' a123456789 ', self.path)
        self.assertEqual(owner.load_owner_cin(self.path), FAKE)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.path.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])  # no temp left behind

    def test_company_number_is_accepted(self):
        owner.save_owner_cin('12345678', self.path)
        self.assertEqual(owner.load_owner_cin(self.path), '12345678')

    def test_missing_file(self):
        with self.assertRaisesRegex(owner.OwnerFileError, 'owner_file_missing'):
            owner.load_owner_cin(self.path)

    def test_readable_by_others_is_refused(self):
        owner.save_owner_cin(FAKE, self.path)
        for mode in (0o644, 0o640, 0o604):
            with self.subTest(mode=oct(mode)):
                os.chmod(self.path, mode)
                with self.assertRaisesRegex(owner.OwnerFileError, 'owner_file_insecure'):
                    owner.load_owner_cin(self.path)

    def test_symlink_is_refused(self):
        owner.save_owner_cin(FAKE, self.path)
        link = self.path.with_name('link.json')
        link.symlink_to(self.path)
        with self.assertRaisesRegex(owner.OwnerFileError, 'owner_file_insecure'):
            owner.load_owner_cin(link)

    def test_bad_content_is_refused(self):
        self.path.parent.mkdir(parents=True)
        for content in ('not json', '[]', '{}', json.dumps({'owner_cin': 'A12345'}),
                        json.dumps({'owner_cin': 'a123456789'})):
            with self.subTest(content=content):
                self.path.write_text(content)
                os.chmod(self.path, 0o600)
                with self.assertRaises(owner.OwnerFileError):
                    owner.load_owner_cin(self.path)

    def test_invalid_id_is_never_written(self):
        for bad in ('', 'A12345678', 'A323456789', '1234567', 'A1234567890'):
            with self.subTest(bad=bad), self.assertRaisesRegex(owner.OwnerFileError, 'owner_cin_invalid'):
                owner.save_owner_cin(bad, self.path)
        self.assertFalse(self.path.exists())

    def test_env_overrides_default_path(self):
        owner.save_owner_cin(FAKE, self.path)
        with mock.patch.dict(os.environ, {'FETC_OWNER_FILE': str(self.path)}):
            self.assertEqual(owner.load_owner_cin(), FAKE)


if __name__ == '__main__':
    unittest.main()
