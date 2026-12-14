"""One on-demand, bounded seek preview cache. The player never waits for a sheet."""

from collections import OrderedDict, namedtuple
import os
import tempfile
import threading
import time
from urllib.parse import quote, urljoin, urlsplit

from .api import ApiError, UrllibTransport
from .bandwidth_probe import parse_rfc3339_ms

Tile = namedtuple("Tile", "sheet column row")
Frame = namedtuple("Frame", "path column row columns rows width height")


class Manifest:
    def __init__(self, data, file_id, base):
        if not isinstance(data, dict) or data.get("file_id") != file_id:
            raise ValueError("Wrong preview file")
        self.interval, self.count, self.width, self.height, self.columns, self.rows = values = [
            data.get(name) for name in ("interval_ms", "thumbnail_count", "thumbnail_width", "thumbnail_height",
                                        "tile_columns", "tile_rows")]
        if not all(type(value) is int and 0 < value <= 2147483647 for value in values):
            raise ValueError("Invalid preview layout")
        if self.width * self.columns > 8192 or self.height * self.rows > 8192:
            raise ValueError("Preview sheet too large")
        self.per_sheet = self.columns * self.rows
        sheets = data.get("sheets")
        if not isinstance(sheets, list) or len(sheets) != (self.count + self.per_sheet - 1) // self.per_sheet:
            raise ValueError("Incomplete preview sheets")
        self.urls = {}
        for sheet in sheets:
            index, path = sheet["index"], sheet["url"]
            if type(index) is not int or index in self.urls or not 0 <= index < len(sheets):
                raise ValueError("Invalid sheet index")
            if not isinstance(path, str) or not path or any(c in path for c in "|\\\r\n"):
                raise ValueError("Invalid preview path")
            url = urljoin(base, path)
            parts = urlsplit(url)
            if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
                    or parts.password is not None or parts.fragment):
                raise ValueError("Invalid preview URL")
            self.urls[index] = url
        self.expires = parse_rfc3339_ms(data.get("expires_at"))
        if self.expires is None:
            raise ValueError("Missing sheet expiration")

    def tile(self, seconds):
        index = max(0, min(self.count - 1, int(seconds * 1000 / self.interval)))
        sheet, cell = divmod(index, self.per_sheet)
        return Tile(sheet, cell % self.columns, cell // self.columns)


class PreviewSheets:
    """One reader coalesces rapid key presses. Only local JPEG paths reach the skin."""

    def __init__(self, client, content_id, file_id, folder):
        self.client = client.background_client()
        self.path = "/watch/{}/trickplay".format(quote(str(content_id), safe=""))
        self.file_id = file_id
        self.folder = folder
        self.transport = UrllibTransport(timeout=5)
        self.manifest = None
        self.unavailable = False
        self.cache = OrderedDict()
        self.pending = threading.Condition()
        self.target = self.ready = None
        self.closed = False
        self.worker = threading.Thread(target=self._run, name="silo-seek", daemon=True)
        self.worker.start()

    def request(self, position):
        with self.pending:
            self.target, self.ready = position, None
            self.pending.notify()

    def take(self):
        with self.pending:
            result, self.ready = self.ready, None
        return result if self.client.scope_current() else None

    def close(self):
        with self.pending:
            self.closed = True
            self.pending.notify()

    def _run(self):
        try:
            while True:
                with self.pending:
                    self.pending.wait_for(lambda: self.closed or self.target is not None)
                    if self.closed or not self.client.scope_current():
                        return
                    position, self.target = self.target, None
                try:
                    frame = None if self.unavailable else self._fetch(position)
                except ApiError as error:
                    self.unavailable = error.status in (403, 404, 405, 501)
                    frame = None
                except (OSError, ValueError, TypeError, KeyError, OverflowError):
                    frame = None
                with self.pending:
                    if not self.closed and self.target is None:
                        self.ready = (position, frame)
                        self.pending.notify_all()
        finally:
            self.transport.opener.close()
            for path in self.cache.values():
                self._remove(path)

    @staticmethod
    def _remove(path):
        try:
            os.unlink(path)
        except OSError:
            pass

    def _fetch(self, position):
        for attempt in range(2):
            layout = self.manifest
            if layout is None or layout.expires <= time.time() * 1000 + 5000:
                data = self.client.request("GET", self.path, params={"file_id": self.file_id})
                layout = self.manifest = Manifest(data, self.file_id, self.client.server_url + "/api/v2" + self.path)
                if layout.expires <= time.time() * 1000:
                    return None
            sheet, column, row = layout.tile(position)
            url = layout.urls[sheet]
            if self.closed or not self.client.scope_current():
                return None
            if url not in self.cache:
                # The signed URL is its own authorization, including on an external storage host.
                status, _, data = self.transport.download(url, {"Accept": "image/jpeg"}, 8 * 1024 * 1024)
                if not attempt and status in (401, 403):
                    self.manifest = None
                    continue
                if status != 200 or not data.startswith(b"\xff\xd8") or self.closed:
                    return None
                out = tempfile.NamedTemporaryFile(dir=self.folder, suffix=".jpg", prefix="ft-seek-", delete=False)
                try:
                    with out:
                        out.write(data)
                except OSError:
                    self._remove(out.name)
                    raise
                self.cache[url] = out.name
                if len(self.cache) > 3:
                    self._remove(self.cache.popitem(last=False)[1])
            self.cache.move_to_end(url)
            return Frame(self.cache[url], column, row, layout.columns, layout.rows, layout.width, layout.height)
        return None
