"""Generated-media checks for resuming analysis and browsing saved labels."""
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from PIL import Image
from PySide6.QtWidgets import QApplication

from desktop_app import VaultWindow
from vault_ai import LocalAI
from vault_core import Catalog, Indexer, file_key

APP = QApplication.instance() or QApplication([])


class IndexResumeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        photos = root / 'photos'
        photos.mkdir()
        self.keys = []
        for name in ('first.jpg', 'second.jpg', 'third.jpg'):
            path = photos / name
            Image.new('RGB', (64, 48), 'blue').save(path)
            self.keys.append(file_key(path))
        self.catalog = Catalog(root / 'cache')
        self.catalog.add_source(photos)
        Indexer(self.catalog).scan()

    def window(self):
        window = VaultWindow(self.catalog.home)
        self.addCleanup(window.close)
        return window

    def test_resume_uses_only_unfinished_items_and_updates_selected_faces(self):
        first, second, third = self.keys
        with self.catalog.connect() as db:
            db.execute('UPDATE media SET ai_done=1 WHERE key=?', (first,))
            face = db.execute(
                'INSERT INTO faces(media_key,x,y,w,h,feature) VALUES(?,0,0,10,10,?)',
                (first, b'feature'),
            ).lastrowid
        self.catalog.name_face(face, 'Saved Name')
        window = self.window()
        seen = []

        class FixtureAI:
            analyze = LocalAI.analyze

            def analyze_photo(self, catalog, key):
                seen.append(key)
                with catalog.connect() as db:
                    db.execute('UPDATE media SET ai_done=1 WHERE key=?', (key,))
                    db.execute(
                        'INSERT INTO faces(media_key,x,y,w,h,feature) VALUES(?,0,0,10,10,?)',
                        (key, b'feature'),
                    )

        window.ai = FixtureAI()
        window.current = self.catalog.row(second)
        window.update_preview()
        self.assertEqual(window.face_row.count(), 1)
        with patch.object(window, 'models_ready', return_value=True):
            window.auto_ai()
            deadline = time.monotonic() + 3
            while window.working and time.monotonic() < deadline:
                APP.processEvents()
                time.sleep(.01)
            self.assertFalse(window.working)
            self.assertEqual(set(seen), {second, third})
            self.assertEqual(self.catalog.ai_pending(), 0)
            self.assertEqual(window.face_row.itemAt(0).widget().text(), 'Name face')
            self.assertEqual(self.catalog.faces(first)[0]['name'], 'Saved Name')
            window.ai_button.click()
            self.assertIn('up to date', window.status.text())

    def test_index_now_resumes_a_paused_job(self):
        window = self.window()
        window.indexer = Indexer(self.catalog)
        window.indexer.pause.set()
        window.working = True
        window.job_kind = 'ai'
        window.ai_button.click()
        self.assertFalse(window.indexer.pause.is_set())

    def test_places_count_unique_media_and_click_filters_exactly(self):
        first, second, third = self.keys
        self.catalog.set_tags(first, ['Place: Kampala', 'place: kampala', 'family'])
        self.catalog.set_tags(second, ['Place: Kampala Road'])
        self.catalog.set_tags(third, ['Kampala'])
        window = self.window()
        window.nav['People'].click()
        self.assertEqual(window.heading.text(), 'People & Places')
        self.assertEqual(window.places.count(), 2)
        self.assertEqual(window.places.item(0).text(), 'Kampala  ·  1 media')
        window.places.itemClicked.emit(window.places.item(0))
        self.assertEqual(window.search.text(), 'Place: Kampala')
        self.assertEqual([row['key'] for row in window.model.rows], [first])
        self.assertEqual([row['key'] for row in window.preview_sequence()], [first])
