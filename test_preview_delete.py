"""Preview deletion tests use generated files and a reversible stand-in for Windows."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image
from PySide6.QtWidgets import QApplication, QMessageBox

from desktop_app import MediaDialog, VaultWindow
from vault_core import Catalog, Indexer, file_key

APP = QApplication.instance() or QApplication([])


class PreviewDeleteTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        photos = self.root / 'photos'
        photos.mkdir()
        self.paths = [photos / name for name in ('first.jpg', 'second.jpg')]
        for path in self.paths:
            Image.new('RGB', (80, 60), 'lavender').save(path)
        self.catalog = Catalog(self.root / 'cache')
        self.catalog.add_source(photos)
        Indexer(self.catalog).scan()
        self.keys = [file_key(path) for path in self.paths]
        self.rows = [self.catalog.row(key) for key in self.keys]
        self.window = VaultWindow(self.catalog.home)
        self.addCleanup(self.window.close)

    def preview(self, rows):
        dialog = MediaDialog(rows[0], self.window, rows=rows)
        self.addCleanup(dialog.close)
        dialog.show()
        return dialog

    def test_cancel_keeps_original_and_dark_red_button_is_preview_only(self):
        dialog = self.preview(self.rows)
        self.assertEqual(dialog.delete_button.objectName(), 'deletePreview')
        self.assertFalse(hasattr(self.window.actions, 'delete_button'))
        with patch('desktop_app.QMessageBox.question', return_value=QMessageBox.StandardButton.Cancel), \
                patch('media_actions.recycle_original') as recycle:
            dialog.delete_button.click()
            recycle.assert_not_called()
        self.assertTrue(self.paths[0].is_file())
        self.assertEqual(self.catalog.count(), 2)

    def test_delete_moves_to_next_and_restore_recovers_saved_details(self):
        first, second = self.keys
        self.catalog.set_tags(first, ['family', 'Place: Kampala'])
        self.catalog.set_favourite(first, True)
        with self.catalog.connect() as db:
            db.execute('UPDATE media SET ai_done=1 WHERE key=?', (first,))
            face = db.execute(
                'INSERT INTO faces(media_key,x,y,w,h,feature) VALUES(?,0,0,8,8,?)',
                (first, b'face'),
            ).lastrowid
        self.catalog.name_face(face, 'Saved person')
        dialog = self.preview(self.rows)
        trash = self.root / 'recycled.jpg'
        with patch('desktop_app.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes), \
                patch('media_actions.recycle_original', side_effect=lambda path: path.rename(trash)):
            dialog.delete_button.click()
        self.assertFalse(self.paths[0].exists())
        self.assertEqual(dialog.row['key'], second)
        self.assertEqual(dialog.counter.text(), '1 / 1')
        self.assertIsNone(self.catalog.row(first))
        self.assertEqual(self.catalog.count(), 1)
        self.assertEqual(self.catalog.places(), [])
        self.assertEqual(self.window.status.text(), 'Moved to the Windows Recycle Bin.')
        trash.rename(self.paths[0])
        Indexer(self.catalog).scan()
        self.assertTrue(self.catalog.row(first)['favourite'])
        self.assertEqual(self.catalog.faces(first)[0]['name'], 'Saved person')
        self.assertEqual(self.catalog.places(), [{'name': 'Kampala', 'count': 1}])

    def test_failed_delete_keeps_original_and_last_item_closes_after_success(self):
        dialog = self.preview([self.rows[0]])
        with patch('desktop_app.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes), \
                patch('desktop_app.QMessageBox.warning') as warning, \
                patch('media_actions.recycle_original', side_effect=OSError('Recycle Bin unavailable')):
            dialog.delete_button.click()
            warning.assert_called_once()
        self.assertTrue(dialog.isVisible())
        self.assertTrue(self.paths[0].is_file())
        self.assertIsNotNone(self.catalog.row(self.keys[0]))
        with patch('desktop_app.QMessageBox.question', return_value=QMessageBox.StandardButton.Yes), \
                patch('media_actions.recycle_original', side_effect=lambda path: path.rename(self.root / 'trash.jpg')):
            dialog.delete_button.click()
        self.assertFalse(dialog.isVisible())
        self.assertIsNone(self.window.current)

    def test_replaced_file_during_confirmation_is_left_alone(self):
        key = self.keys[0]
        dialog = self.preview(self.rows)

        def change_file(*args):
            with self.paths[0].open('ab') as image:
                image.write(b'new content')
            return QMessageBox.StandardButton.Yes

        with patch('desktop_app.QMessageBox.question', side_effect=change_file), \
                patch('desktop_app.QMessageBox.warning') as warning, \
                patch('media_actions.recycle_original') as recycle:
            dialog.delete_button.click()
            warning.assert_called_once()
            recycle.assert_not_called()
        self.assertTrue(self.paths[0].is_file())
        self.assertIsNotNone(self.catalog.row(key))
