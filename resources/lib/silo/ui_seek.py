"""Directional seek strip over fullscreen video. OK seeks once, Back leaves playback alone."""

import xbmcgui
import xbmcvfs

from .trickplay import PreviewSheets
from .ui_common import ACTION_DOWN, ACTION_LEFT, ACTION_RIGHT, ACTION_UP, BACK_ACTIONS
from .ui_overlay import forward_transport
from .ui_player import clock

STEPS = {ACTION_LEFT: -10, ACTION_RIGHT: 10, ACTION_UP: 60, ACTION_DOWN: -60}
WIDTH, HEIGHT = 448, 252


def open_preview(addon_path, client, content_id, file_id, position, duration):
    window = SeekWindow("SiloSeek.xml", addon_path, "Default", "1080i")
    window.duration = duration
    window.position = position
    window.finished = False
    window.chosen = None
    window.image = None
    window.sheets = PreviewSheets(client, content_id, file_id, xbmcvfs.translatePath("special://temp/"))
    try:
        window.show()
    except Exception:
        window.sheets.close()
        raise
    return window


class SeekWindow(xbmcgui.WindowXMLDialog):
    def onInit(self):
        self.move(0)

    def move(self, delta):
        if self.finished:
            return
        self.position = max(0, min(self.duration - 1, self.position + delta))
        self.setProperty("silo.time", "{}  /  {}".format(clock(self.position), clock(self.duration)))
        self.setProperty("silo.status", "Loading preview…")
        self.getControl(905).setWidth(max(1, round(568 * self.position / self.duration)))
        self.sheets.request(self.position)

    def onAction(self, action):
        key = action.getId()
        if key in BACK_ACTIONS:
            self.close()
        elif key in STEPS:
            self.move(STEPS[key])
        else:
            forward_transport(key)

    def onClick(self, control_id):
        if control_id == 100 and not self.finished:
            self.chosen = self.position
            self.close()

    def poll(self):
        if self.finished:
            return
        result = self.sheets.take()
        if not result or result[0] != self.position:
            return
        tile = result[1]
        viewport = self.getControl(902)
        if tile is None:
            viewport.setVisible(False)
            self.setProperty("silo.status", "Preview unavailable")
            return
        # The grouplist clips its single child. Move the entire image behind that viewport
        # by a whole number of cells, preserving the file's actual aspect ratio.
        scale = min(WIDTH / tile.width, HEIGHT / tile.height)
        width, height = max(1, round(tile.width * scale)), max(1, round(tile.height * scale))
        left, top = (WIDTH - width) // 2, (HEIGHT - height) // 2
        # Kodi's Python API cannot resize a grouplist. Mask the two unused edges so
        # ultrawide and 4:3 tiles never expose part of the neighbouring scene.
        if width < WIDTH:
            edges = [(0, 0, left, HEIGHT), (left + width, 0, WIDTH - left - width, HEIGHT)]
        else:
            edges = [(0, 0, WIDTH, top), (0, top + height, WIDTH, HEIGHT - top - height)]
        for control, (x, y, w, h) in enumerate(edges, 906):
            edge = self.getControl(control)
            edge.setPosition(x, y)
            edge.setWidth(max(w, 1))
            edge.setHeight(max(h, 1))
            edge.setVisible(w > 0 and h > 0)
        sheet = self.getControl(903)
        sheet.setWidth(width * tile.columns)
        sheet.setHeight(height * tile.rows)
        sheet.setPosition(left - tile.column * width, top - tile.row * height)
        if self.image != tile.path:
            sheet.setImage(tile.path, False)
            self.image = tile.path
        self.setProperty("silo.status", "")
        viewport.setVisible(True)

    def close(self):
        if not self.finished:
            self.finished = True
            self.sheets.close()
            super().close()
