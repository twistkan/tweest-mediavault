import json
from pathlib import Path
import tempfile
import unittest

from recover_labels import migrate, open_catalog
from vault_core import Catalog


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.old = Catalog(self.root / 'old')
        self.current = Catalog(self.root / 'current')
        for catalog in (self.old, self.current):
            with catalog.connect() as db:
                db.execute("INSERT INTO sources(id,path) VALUES(1,'fixtures')")
                for key in ('match', 'conflict', 'pending', 'mismatch', 'different-detection'):
                    stamp = 20 if catalog is self.current and key == 'mismatch' else 10
                    done = int(key != 'pending' or catalog is self.old)
                    db.execute('''
                        INSERT INTO media(key,source,path,name,kind,size,mtime,thumb,ai_done,embedding)
                        VALUES(?,1,?,?,'photo',50,?,?,?,?)
                    ''', (key, f'fixtures/{key}.jpg', key, stamp,
                          f'{catalog.home.name}-thumbnail', done, b'analysis' if done else None))
                    if not done:
                        continue
                    feature = b'other' if key == 'different-detection' and catalog is self.current else b'vector'
                    face_id = db.execute(
                        'INSERT INTO faces(media_key,x,y,w,h,feature) VALUES(?,0,0,8,8,?)', (key, feature)
                    ).lastrowid
                    if catalog is self.old or key == 'conflict':
                        person = 'Old Name' if catalog is self.old else 'Current Name'
                        person_id = db.execute('INSERT INTO people(name,feature) VALUES(?,?)',
                                               (person, feature)).lastrowid
                        db.execute('UPDATE faces SET person=?,confirmed=1 WHERE id=?', (person_id, face_id))
        self.old.set_tags('match', ['family', 'Place: Kampala'])
        self.current.set_tags('match', ['family', 'new tag'])
        self.current.set_favourite('match', True)

    def test_preview_merge_backup_preservation_and_repeat(self):
        old_before = self.old.database.read_bytes()
        target_before = self.current.database.read_bytes()
        report, backup = migrate(self.old.database, self.current.database)
        self.assertIsNone(backup)
        self.assertEqual(old_before, self.old.database.read_bytes())
        self.assertEqual(target_before, self.current.database.read_bytes())
        self.assertEqual(report, {'tags_added': 1, 'names_added': 2, 'labels_already_present': 0,
                                  'unmatched_items': 1, 'faces_skipped': 2, 'dates_added': 0})
        self.assertEqual(migrate(self.old.database, self.current.database, expected=report)[0], report)
        backup_path, = (self.current.home / 'recovery-backups').glob('*.sqlite3')
        with self.current.connect() as db:
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
        db = open_catalog(backup_path)
        try:
            self.assertEqual(db.execute("SELECT tags FROM annotations WHERE key='match'").fetchone()[0],
                             '["family", "new tag"]')
            self.assertEqual(db.execute("SELECT ai_done FROM media WHERE key='pending'").fetchone()[0], 0)
        finally:
            db.close()
        self.assertEqual(self.current.faces('match')[0]['name'], 'Old Name')
        self.assertEqual(self.current.faces('pending')[0]['name'], 'Old Name')
        self.assertEqual(self.current.faces('conflict')[0]['name'], 'Current Name')
        self.assertIsNone(self.current.faces('mismatch')[0]['name'])
        row = self.current.row('match')
        self.assertEqual(row['thumb'], 'current-thumbnail')
        self.assertTrue(row['favourite'])
        self.assertEqual(json.loads(row['tags']), ['family', 'new tag', 'Place: Kampala'])
        again, _ = migrate(self.old.database, self.current.database)
        self.assertEqual((again['tags_added'], again['names_added']), (0, 0))
        self.assertEqual(old_before, self.old.database.read_bytes())

    def test_changed_results_roll_back_and_same_file_rejected(self):
        report, _ = migrate(self.old.database, self.current.database)
        self.current.set_tags('match', ['family', 'Place: Kampala', 'current'])
        with self.assertRaisesRegex(ValueError, 'changed'):
            migrate(self.old.database, self.current.database, expected=report)
        self.assertIsNone(self.current.faces('match')[0]['name'])
        self.assertFalse((self.current.home / 'recovery-backups').exists())
        with self.assertRaisesRegex(ValueError, 'different'):
            migrate(self.old.database, self.old.database)


if __name__ == '__main__':
    unittest.main()
