"""Preview geometry, short-lived image cache, remote controls and stale responses."""

import importlib
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from xml.etree import ElementTree

from resources.lib.silo.api import ApiError
from resources.lib.silo.trickplay import Frame, Manifest, PreviewSheets

BASE = "https://silo.invalid/api/v2/watch/episode/trickplay"
MANIFEST = {"file_id": "42", "expires_at": "2099-01-01T00:00:00Z", "interval_ms": 5000,
            "thumbnail_count": 8, "thumbnail_width": 160, "thumbnail_height": 90,
            "tile_columns": 3, "tile_rows": 2,
            "sheets": [{"index": 1, "url": "https://media.invalid/tile.jpg?sig=example"},
                       {"index": 0, "url": "/local/first.jpg"}]}


class ManifestTests(unittest.TestCase):
    def test_exact_time_and_sheet_boundaries_and_last_partial_row(self):
        manifest = Manifest(MANIFEST, "42", BASE)
        self.assertEqual(manifest.urls[0], "https://silo.invalid/local/first.jpg")
        self.assertEqual(manifest.tile(4.999), (0, 0, 0))
        self.assertEqual(manifest.tile(5), (0, 1, 0))
        self.assertEqual(manifest.tile(29.999), (0, 2, 1))
        self.assertEqual(manifest.tile(30), (1, 0, 0))
        self.assertEqual(manifest.tile(999), (1, 1, 0))

    def test_rejects_mismatched_sparse_unsafe_or_oversized_sheets(self):
        for change in ({"file_id": "43"}, {"tile_rows": 1000}, {"interval_ms": 0}, {"thumbnail_count": False},
                       {"sheets": []}, {"sheets": [MANIFEST["sheets"][0]] * 2}, {"expires_at": "invalid"},
                       {"sheets": [{"index": 0, "url": "file:///image"}, MANIFEST["sheets"][0]]}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                Manifest(dict(MANIFEST, **change), "42", BASE)


class SheetTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock(server_url="https://silo.invalid")
        self.client.background_client.return_value = self.client
        self.client.scope_current.return_value = True
        self.client.request.return_value = MANIFEST
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache = PreviewSheets(self.client, "episode:1", "42", tmp.name)
        self.addCleanup(self.stop)
        self.cache.transport.download = Mock(return_value=(200, {}, b"\xff\xd8sample\xff\xd9"))

    def stop(self):
        self.cache.close()
        self.cache.worker.join(2)
        self.assertFalse(self.cache.worker.is_alive())

    def read(self, position):
        self.cache.request(position)
        with self.cache.pending:
            self.assertTrue(self.cache.pending.wait_for(lambda: self.cache.ready is not None, 2))
        return self.cache.take()[1]

    def test_one_download_for_nearby_frames_and_cleanup_on_close(self):
        first, second = self.read(0), self.read(15)
        self.assertEqual(first.path, second.path)
        self.assertEqual((second.column, second.row), (0, 1))
        self.client.request.assert_called_once_with("GET", "/watch/episode%3A1/trickplay", params={"file_id": "42"})
        self.cache.transport.download.assert_called_once_with("https://silo.invalid/local/first.jpg",
                                                               {"Accept": "image/jpeg"}, 8 * 1024 * 1024)
        other = self.read(31)
        self.assertNotEqual(first.path, other.path)
        self.assertEqual(self.cache.transport.download.call_args.args[1], {"Accept": "image/jpeg"})
        self.assertTrue(Path(first.path).exists())
        self.stop()
        self.assertFalse(Path(first.path).exists())
        self.assertFalse(Path(other.path).exists())

    def test_refreshes_an_expired_signature_once(self):
        self.cache.transport.download.side_effect = [(403, {}, b""), (200, {}, b"\xff\xd8sample\xff\xd9")]
        self.assertIsNotNone(self.read(31))
        self.assertEqual(self.client.request.call_count, 2)

    def test_a_missing_manifest_keeps_the_time_control_without_repeated_requests(self):
        self.client.request.side_effect = ApiError(404, "none")
        self.assertIsNone(self.read(20))
        self.assertIsNone(self.read(30))
        self.client.request.assert_called_once()
        self.cache.transport.download.assert_not_called()

    def test_slow_sheet_never_replaces_a_later_seek(self):
        started, release = threading.Event(), threading.Event()

        def download(*_):
            started.set()
            release.wait(2)
            return 200, {}, b"\xff\xd8sample\xff\xd9"

        self.cache.transport.download.side_effect = download
        self.cache.request(0)
        self.assertTrue(started.wait(1))
        self.cache.request(10)
        self.cache.request(35)
        release.set()
        with self.cache.pending:
            self.assertTrue(self.cache.pending.wait_for(lambda: self.cache.ready is not None, 2))
        position, frame = self.cache.take()
        self.assertEqual((position, frame.column, frame.row), (35, 1, 0))


class SeekWindowTests(unittest.TestCase):
    def window(self):
        class Dialog:
            def close(self):
                pass

        stubs = {"xbmcgui": SimpleNamespace(WindowXMLDialog=Dialog), "xbmc": Mock(), "xbmcvfs": Mock()}
        with patch.dict("sys.modules", stubs):
            module = importlib.import_module("resources.lib.silo.ui_seek")
        window = module.SeekWindow()
        window.finished = False
        window.chosen = window.image = None
        window.duration, window.position = 100, 25
        window.sheets, window.setProperty = Mock(), Mock()
        controls = {}
        window.getControl = lambda key: controls.setdefault(key, Mock())
        return window

    def test_tile_offsets_and_the_skin_viewport_match(self):
        window = self.window()
        window.sheets.take.return_value = (25, Frame("sheet.jpg", 2, 1, 3, 2, 160, 90))
        window.poll()
        image = window.getControl(903)
        image.setWidth.assert_called_once_with(1344)
        image.setHeight.assert_called_once_with(504)
        image.setPosition.assert_called_once_with(-896, -252)
        image.setImage.assert_called_once_with("sheet.jpg", False)
        path = Path(__file__).resolve().parents[1] / "resources/skins/Default/1080i/SiloSeek.xml"
        view = ElementTree.parse(path).find(".//control[@type='grouplist']")
        self.assertEqual((view.findtext("width"), view.findtext("height")), ("448", "252"))
        self.assertIsNotNone(view.find(".//control[@id='903']"))

    def test_back_and_ok_and_bounds(self):
        window = self.window()
        window.onAction(Mock(getId=lambda: 2))
        self.assertEqual(window.position, 35)
        window.move(200)
        self.assertEqual(window.position, 99)
        window.move(-200)
        window.onClick(100)
        self.assertEqual(window.chosen, 0)
        window.sheets.close.assert_called_once()
        other = self.window()
        other.onAction(Mock(getId=lambda: 10))
        self.assertTrue(other.finished)
        self.assertIsNone(other.chosen)
