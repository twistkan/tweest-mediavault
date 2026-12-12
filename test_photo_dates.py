"""Date corrections take precedence and stay local to the library."""
from pathlib import Path
import hashlib
import shutil
import sqlite3
import tempfile
import unittest

from PIL import Image
from PySide6.QtCore import QDate, QTimer
from PySide6.QtWidgets import QApplication, QDateEdit, QDialogButtonBox

from desktop_app import MediaDialog, VaultWindow
from label_backup import export_labels, restore_labels
from vault_core import Catalog, Indexer, file_key

APP = QApplication.instance() or QApplication([])


class PhotoDateTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        photos = self.root / 'photos' / '2024' / 'March'
        photos.mkdir(parents=True)
        self.photo = photos / 'photo.jpg'
        self.other = photos / 'other.jpg'
        Image.new('RGB', (80, 60), 'blue').save(self.photo)
        Image.new('RGB', (80, 60), 'red').save(self.other)
        self.key = file_key(self.photo)
        self.catalog = Catalog(self.root / 'cache')
        self.catalog.add_source(photos.parent.parent)
        Indexer(self.catalog).scan()

    def test_date_overrides_folder_filters_and_survives_rescan_and_restart(self):
        original = hashlib.sha256(self.photo.read_bytes()).digest()
        self.catalog.set_photo_date(self.key, '2002-12-15')
        self.catalog.set_photo_date(file_key(self.other), '2002-12-25')
        self.assertEqual([row['date'] for row in self.catalog.items(year='2002', month='12')],
                         ['2002-12-25', '2002-12-15'])
        self.assertEqual(self.catalog.items(year='2024', month='03', count_only=True), 0)
        self.assertEqual(hashlib.sha256(self.photo.read_bytes()).digest(), original)
        # Force a fresh scan even though the file content itself has not changed.
        Path(self.catalog.row(self.key)['thumb']).unlink()
        Indexer(self.catalog).scan()
        reopened = Catalog(self.catalog.home)
        self.assertEqual(reopened.row(self.key)['manual_date'], '2002-12-15')
        reopened.set_photo_date(self.key, None)
        self.assertEqual(reopened.items(year='2024', month='03')[0]['key'], self.key)

    def test_existing_catalog_is_upgraded_in_place(self):
        self.catalog.set_tags(self.key, ['kept'])
        self.catalog.set_favourite(self.key, True)
        with self.catalog.connect() as db:
            db.execute('ALTER TABLE media DROP COLUMN manual_date')
        upgraded = Catalog(self.catalog.home)
        self.assertIsNone(upgraded.row(self.key)['manual_date'])
        self.assertIn('kept', upgraded.row(self.key)['tags'])
        self.assertTrue(upgraded.row(self.key)['favourite'])
        self.assertEqual(upgraded.count(), 2)

    def test_reconnected_photo_keeps_the_correction(self):
        from reconnect_media import reconnect

        self.catalog.set_photo_date(self.key, '2002-12-15')
        elsewhere = self.root / 'photos' / '2025'
        elsewhere.mkdir()
        moved = elsewhere / self.photo.name
        self.photo.rename(moved)
        Indexer(self.catalog).scan()
        new_key = file_key(moved)
        reconnect(self.catalog, self.key, new_key)
        self.assertEqual(self.catalog.row(new_key)['manual_date'], '2002-12-15')
        self.assertEqual(self.catalog.items(year='2002', month='12')[0]['key'], new_key)

    def test_invalid_dates_and_nonphotos_are_rejected(self):
        for invalid in ('2002-02-29', '20021215', '0000-12-05'):
            with self.assertRaises(ValueError):
                self.catalog.set_photo_date(self.key, invalid)
        with self.catalog.connect() as db:
            db.execute("UPDATE media SET kind='video' WHERE key=?", (self.key,))
        with self.assertRaisesRegex(ValueError, 'photo'):
            self.catalog.set_photo_date(self.key, '2002-12-15')

    def test_native_preview_saves_and_resets_date(self):
        window = VaultWindow(self.catalog.home)
        self.addCleanup(window.close)
        window.current = self.catalog.row(self.key)
        window.update_preview()
        preview = MediaDialog(window.current, window, rows=self.catalog.items())
        self.addCleanup(preview.close)
        preview.show()

        def save_date():
            dialog = APP.activeModalWidget()
            dialog.findChild(QDateEdit).setDate(QDate(2002, 12, 15))
            dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Save).click()

        QTimer.singleShot(0, save_date)
        preview.date_button.click()
        self.assertIn('2002-12-15 (manual)', preview.path_label.text())
        self.assertGreaterEqual(window.year.findData('2002'), 0)
        window.year.setCurrentIndex(window.year.findData('2002'))
        window.month.setCurrentIndex(window.month.findData('12'))
        self.assertEqual([row['key'] for row in window.model.rows], [self.key])

        def reset_date():
            dialog = APP.activeModalWidget()
            controls = dialog.findChild(QDialogButtonBox)
            next(button for button in controls.buttons() if button.text() == 'Use original date').click()

        QTimer.singleShot(0, reset_date)
        preview.date_button.click()
        self.assertIsNone(self.catalog.row(self.key)['manual_date'])
        self.assertEqual(window.year.findData('2002'), -1)

    def test_portable_restore_of_date_only_preserves_current_correction(self):
        self.catalog.set_photo_date(self.key, '2002-12-15')
        portable = self.root / 'test.mvlabels'
        self.assertEqual(export_labels(self.catalog, portable)['saved'], 1)
        self.assertNotIn(b'photo.jpg', portable.read_bytes())
        nearby = self.root / 'relocated'
        nearby.mkdir()
        renamed = nearby / 'renamed.jpg'
        shutil.copyfile(self.photo, renamed)
        destination = Catalog(self.root / 'destination')
        destination.add_source(nearby)
        Indexer(destination).scan()
        expected, _ = restore_labels(destination, portable)
        self.assertEqual(expected['dates_added'], 1)
        self.assertEqual(expected['tags_added'], 0)
        _, rollback = restore_labels(destination, portable, expected=expected)
        self.assertTrue(rollback.is_file())
        key = file_key(renamed)
        self.assertEqual(destination.row(key)['date'], '2002-12-15')
        destination.set_photo_date(key, '2003-01-20')
        self.assertEqual(restore_labels(destination, portable)[0]['dates_added'], 0)
        self.assertEqual(destination.row(key)['date'], '2003-01-20')

    def test_v1_backup_remains_restorable(self):
        self.catalog.set_tags(self.key, ['legacy tag'])
        portable = self.root / 'old.mvlabels'
        export_labels(self.catalog, portable)
        db = sqlite3.connect(portable)
        try:
            db.execute('ALTER TABLE media DROP COLUMN manual_date')
            db.execute('PRAGMA user_version=1')
            db.commit()
        finally:
            db.close()
        self.catalog.set_tags(self.key, [])
        expected, _ = restore_labels(self.catalog, portable)
        self.assertEqual((expected['tags_added'], expected['dates_added']), (1, 0))
        restore_labels(self.catalog, portable, expected=expected)
        self.assertIn('legacy tag', self.catalog.row(self.key)['tags'])
