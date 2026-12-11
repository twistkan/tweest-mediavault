"""Generated-media tests for portable labels and thumbnail recovery."""
from hashlib import sha256
from pathlib import Path
import shutil
import tempfile
import time
import unittest
from unittest.mock import patch

from PIL import Image
from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton

from desktop_app import VaultWindow
from label_backup import export_labels, restore_labels
from vault_core import Catalog, Indexer, file_key, repair_thumbnail

APP = QApplication.instance() or QApplication([])


class LabelBackupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.before = root / 'before'
        self.after = root / 'after'
        self.before.mkdir()
        self.after.mkdir()
        self.photo = self.before / 'original.jpg'
        Image.new('RGB', (96, 72), 'blue').save(self.photo)
        self.old = Catalog(root / 'old')
        self.old.add_source(self.before)
        Indexer(self.old).scan()
        self.current = Catalog(root / 'new')
        self.current.add_source(self.after)
        self.backup = root / 'my-labels.mvlabels'
        key = file_key(self.photo)
        self.old.set_tags(key, ['family', 'Place: Kampala'])
        with self.old.connect() as db:
            db.execute('UPDATE media SET ai_done=1,embedding=? WHERE key=?', (b'analysis', key))
            face = db.execute('INSERT INTO faces(media_key,x,y,w,h,feature) VALUES(?,0,0,12,12,?)',
                              (key, b'vector')).lastrowid
        self.old.name_face(face, 'Saved Name')

    def test_restore_after_path_and_name_change_preserves_current_tags(self):
        report = export_labels(self.old, self.backup)
        self.assertEqual(report, {'saved': 1, 'unavailable': 0})
        with self.assertRaises(FileExistsError):
            export_labels(self.old, self.backup)
        self.assertNotIn(b'original.jpg', self.backup.read_bytes())
        self.assertNotIn(self.photo.read_bytes(), self.backup.read_bytes())
        moved = self.after / 'renamed.jpg'
        shutil.move(self.photo, moved)
        Indexer(self.current).scan()
        key = file_key(moved)
        self.current.set_tags(key, ['new tag'])
        expected, _ = restore_labels(self.current, self.backup)
        self.assertEqual((expected['tags_added'], expected['names_added']), (2, 1))
        self.assertEqual(self.current.faces(key), [])
        _, rollback = restore_labels(self.current, self.backup, expected=expected)
        self.assertTrue(rollback.is_file())
        self.assertEqual(self.current.faces(key)[0]['name'], 'Saved Name')
        self.assertIn('new tag', self.current.row(key)['tags'])
        self.assertEqual(self.current.places(), [{'name': 'Kampala', 'count': 1}])
        repeated, _ = restore_labels(self.current, self.backup)
        self.assertEqual((repeated['tags_added'], repeated['names_added']), (0, 0))

    def test_people_page_buttons_back_up_and_restore_after_confirmation(self):
        copied = self.after / 'copy.jpg'
        shutil.copyfile(self.photo, copied)
        Indexer(self.current).scan()
        old_window = VaultWindow(self.old.home)
        self.addCleanup(old_window.close)
        old_window.nav['People'].click()
        with patch('desktop_app.QFileDialog.getSaveFileName', return_value=(str(self.backup), '')), \
                patch('desktop_app.QMessageBox.information'):
            next(button for button in old_window.findChildren(QPushButton)
                 if button.text() == 'Back up labels…').click()
            self.wait_for_jobs(old_window)
        self.assertTrue(self.backup.is_file())

        current_window = VaultWindow(self.current.home)
        self.addCleanup(current_window.close)
        current_window.nav['People'].click()
        with patch('desktop_app.QFileDialog.getOpenFileName', return_value=(str(self.backup), '')), \
                patch('desktop_app.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes) as confirm:
            next(button for button in current_window.findChildren(QPushButton)
                 if button.text() == 'Restore labels…').click()
            self.wait_for_jobs(current_window)
        confirm.assert_called_once()
        self.assertEqual(self.current.faces(file_key(copied))[0]['name'], 'Saved Name')
        self.assertIn('Saved Name', current_window.people.item(0).text())

    def wait_for_jobs(self, window):
        deadline = time.monotonic() + 5
        while window.working and time.monotonic() < deadline:
            APP.processEvents()
            time.sleep(.01)
        self.assertFalse(window.working)

    def test_label_restore_yields_running_index_at_photo_boundary(self):
        window = VaultWindow(self.old.home)
        self.addCleanup(window.close)
        window.indexer = Indexer(self.old)
        window.working = True
        window.job_kind = 'ai'
        with patch('desktop_app.QFileDialog.getOpenFileName', return_value=('', '')) as pick, \
                patch('desktop_app.QTimer.singleShot') as later:
            window.restore_label_backup()
            pick.assert_not_called()
            self.assertTrue(window.indexer.stop.is_set())
            window.on_result(None)
            pick.assert_called_once()
            later.assert_called_once_with(180, window.auto_ai)

    def test_ambiguous_duplicate_content_not_applied(self):
        export_labels(self.old, self.backup)
        for name in ('a.jpg', 'b.jpg'):
            shutil.copyfile(self.photo, self.after / name)
        Indexer(self.current).scan()
        result, _ = restore_labels(self.current, self.backup)
        self.assertEqual(result['unmatched_items'], 1)
        self.assertEqual(result['names_added'], 0)

    def test_missing_or_changed_file_and_wrong_backup_are_reported(self):
        self.photo.unlink()
        self.assertEqual(export_labels(self.old, self.backup), {'saved': 0, 'unavailable': 1})
        self.assertFalse(self.backup.exists())
        with self.assertRaisesRegex(ValueError, 'MediaVault label backup'):
            restore_labels(self.current, self.old.database)

    def test_repair_corrupt_thumbnail_through_button_preserves_labels(self):
        key = file_key(self.photo)
        row = self.old.row(key)
        thumbnail = Path(row['thumb'])
        thumbnail.write_bytes(b'damaged jpeg')
        checksum = sha256(self.photo.read_bytes()).digest()
        window = VaultWindow(self.old.home)
        self.addCleanup(window.close)
        window.show()
        window.select(window.model.index(0))
        self.assertTrue(window.repair_button.isVisible())
        window.repair_button.click()
        deadline = time.monotonic() + 5
        while window.working and time.monotonic() < deadline:
            APP.processEvents()
            time.sleep(.01)
        self.assertFalse(window.working)
        with Image.open(thumbnail) as image:
            image.load()
            self.assertEqual(image.size, (320, 320))
        self.assertFalse(window.repair_button.isVisible())
        self.assertEqual(self.old.faces(key)[0]['name'], 'Saved Name')
        self.assertEqual(self.old.row(key)['embedding'], b'analysis')
        self.assertEqual(sha256(self.photo.read_bytes()).digest(), checksum)

    def test_repair_refuses_changed_original(self):
        key = file_key(self.photo)
        with self.photo.open('ab') as target:
            target.write(b'changed')
        with self.assertRaisesRegex(ValueError, 'changed'):
            repair_thumbnail(self.old, key)


if __name__ == '__main__':
    unittest.main()
