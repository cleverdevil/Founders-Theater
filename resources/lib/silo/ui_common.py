"""Kodi helpers shared by the Silo windows: actions, debouncing, card items."""

from copy import copy
import threading

import xbmcgui

from . import kodi_settings, present, svc_boxsets, svc_personal

BACK_ACTIONS = frozenset({9, 10, 92, 216, 247, 257, 61448})
# Kodi actions that open a card's context menu: ContextMenu (the Menu key; the default keymap
# also sends it for a long press of OK), a right click and a long mouse click.
CONTEXT_ACTIONS = frozenset([117, 101, 108])
ACTION_LEFT, ACTION_RIGHT, ACTION_UP, ACTION_DOWN = 1, 2, 3, 4
ACTION_SELECT = 7
ACTION_MOUSE_MOVE = 107
# Android waits about 150 ms after focus settles before swapping the hero.
SETTLE_SECONDS = 0.15


# A movie can request three optional rails while a grid is fetching its next page.
_READ_SLOTS = threading.BoundedSemaphore(4)


def background_client(client):
    """Bind callbacks that can run later to the selected profile."""
    return client.background_client() if hasattr(type(client), "background_client") else client


class WindowReads:
    """Run independent reads off the input thread. Serialize delivery and discard old results."""

    def __init__(self):
        self._delivery = threading.RLock()
        self._generation = 0

    def cancel(self):
        with self._delivery:
            self._generation += 1

    def submit(self, application, read, display):
        client = application.client
        reader = background_client(client)
        if reader is client:
            # A client without a profile-bound copy cannot safely outlive this call.
            try:
                result = read(application)
            except Exception:
                result = None
            display(result)
            return
        scoped = copy(application)
        scoped.client = reader
        generation = self._generation

        def current():
            return (generation == self._generation and application.client is client
                    and scoped.client.scope_current())

        def work():
            try:
                with _READ_SLOTS:
                    if not current():
                        return
                    result = read(scoped)
            except Exception:
                result = None
            with self._delivery:
                if current():
                    try:
                        display(result)
                    except RuntimeError:
                        pass  # The window or profile closed.

        worker = threading.Thread(target=work, name="silo-window-read", daemon=True)
        worker.start()
        return worker


class Debouncer:
    """Run ``callback`` once, ``delay`` seconds after the last ``trigger``."""

    def __init__(self, callback, delay=SETTLE_SECONDS):
        self.callback = callback
        self.delay = delay
        self._timer = None
        self._lock = threading.Lock()

    def trigger(self):
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
            self._timer = threading.Timer(self.delay, self._fire)
            self._timer.daemon = True
            self._timer.start()

    def _fire(self):
        with self._lock:
            self._timer = None
        try:
            self.callback()
        except Exception:  # A late timer must never crash Kodi's script thread.
            pass

    def cancel(self):
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None


def voice_hint(condition=None, build=None, setting=None):
    """How to start speech in Kodi's keyboard on this device, or "" where it has none.

    Kodi 20+ takes speech in its own keyboard on Android and macOS (xbmc PRs 21330
    and 21384), started by a long press of Enter or Return, Menu, Play/Pause or the
    search key. No add-on API starts it, so the search headings say which key does.
    iOS shows the system keyboard; tvOS, Windows and Linux have no speech.
    """
    try:
        if condition is None or build is None:
            import xbmc

            condition = condition or xbmc.getCondVisibility
            build = xbmc.getInfoLabel("System.BuildVersion") if build is None else build
        if int(str(build).split(".")[0]) < 20:
            return ""
        if condition("System.Platform.Android"):
            # Kodi 23 shows Android's own keyboard unless "Use Kodi virtual keyboard" is on.
            kodi_keyboard = (setting or kodi_settings.get_bool)(kodi_settings.APPLICATION_KEYBOARD)
            return "" if kodi_keyboard is False else "hold OK to speak"
        return "hold Return to speak" if condition("System.Platform.OSX") else ""
    except (ImportError, AttributeError, RuntimeError, TypeError, ValueError):
        return ""


def search_heading(text, note=""):
    """A keyboard heading with its note and, where Kodi takes speech, how to start it."""
    notes = [part for part in (note, voice_hint()) if part]
    return "{} ({})".format(text, "; ".join(notes)) if notes else text


def card_menu(application, item, kinds=svc_personal.MARK_KINDS, before=(), after=()):
    """A title card's long-press menu (Android TvMediaCardContextMenu): ``before`` entries, the
    marks, then ``after``, each (key, label). A mark is applied here, on the server and on the
    card itself. Returns the chosen key, or None when cancelled or when the change failed."""
    entries = list(before) + svc_personal.mark_entries(item, kinds) + list(after)
    choice = application.dialog.contextmenu([label for _key, label in entries])
    if not isinstance(choice, int) or not 0 <= choice < len(entries):
        return None
    key = entries[choice][0]
    if key in kinds and application.guard(lambda: svc_personal.toggle_mark(application.client, item, key)) is None:
        return None
    return key


def update_card(control, position, item, image):
    """Show a card's new watched state and progress in place; its row is not reloaded."""
    data = present.card(item, image)
    try:
        entry = control.getListItem(position)
        entry.setProperty("silo.watched", "true" if data["watched"] else "")
        entry.setProperty("silo.progress", str(data["progress"]) if data["progress"] else "")
    except (RuntimeError, AttributeError):
        pass


def append_items(control, items):
    """Add the next page to a list the viewer may be scrolling, keeping their place.

    Kodi's ``ControlList.addItems`` rebinds the whole container and selects its first item,
    so without this every page that arrives while the viewer moves through a long grid or
    row throws them back to the start.
    """
    if not items:
        return
    try:
        position = control.getSelectedPosition()
    except RuntimeError:
        position = -1
    control.addItems(items)
    if isinstance(position, int) and position > 0:
        control.selectItem(position)


def set_properties(window, values):
    for key, value in values.items():
        window.setProperty(key, "" if value is None else str(value))


def card_list_item(item, image, wide=False):
    """A ListItem for a row or grid card.

    Properties: silo.badge (``S2 · E8`` on wide cards), silo.progress
    (whole percent, "" when none), silo.watched ("true"/""), silo.plot.
    ``ListItem.PercentPlayed`` also reports the progress for progress bars.
    """
    data = present.card(item, image, wide)
    result = xbmcgui.ListItem(label=data["label"], label2=data["label2"])
    result.setArt({key: value for key, value in data["art"].items() if value})
    result.setProperty("silo.badge", data["badge"])
    result.setProperty("silo.progress", str(data["progress"]) if data["progress"] else "")
    result.setProperty("silo.watched", "true" if data["watched"] else "")
    result.setProperty("silo.plot", str(item.get("overview") or ""))
    if data["progress"]:
        try:
            result.getVideoInfoTag().setResumePoint(float(data["progress"]), 100.0)
        except (AttributeError, TypeError):
            pass
    return result


def collection_list_item(collection, image):
    """A ListItem for a collection card: its title over its size, with its poster."""
    result = xbmcgui.ListItem(label=collection.get("title") or "Collection",
                              label2=present.count_text(collection.get("count")))
    poster, backdrop = image(collection, "poster"), image(collection, "backdrop")
    result.setArt({key: value for key, value in {"poster": poster or backdrop, "fanart": backdrop,
                                                 "thumb": backdrop or poster}.items() if value})
    result.setProperty("silo.plot", collection.get("overview") or "")
    return result


def box_set_list_item(found, image):
    """A search result's box set card: its poster under two sleeves, a Box set badge, the film
    count in the corner and the watched share as the progress bar (Android TvCatalogGrid).
    Property silo.box_set ("true") switches the card's skin to that look."""
    result = xbmcgui.ListItem(label=found["title"], label2=svc_boxsets.card_caption(found))
    poster = image(found, "poster")
    if poster:
        result.setArt({"poster": poster, "thumb": poster})
    percent = svc_boxsets.watched_percent(found)
    result.setProperty("silo.box_set", "true")
    result.setProperty("silo.corner", svc_boxsets.film_count(found["movie_count"]))
    result.setProperty("silo.progress", str(percent) if percent else "")
    result.setProperty("silo.watched", "")
    result.setProperty("silo.plot", found["overview"])
    if percent:
        try:
            result.getVideoInfoTag().setResumePoint(float(percent), 100.0)
        except (AttributeError, TypeError):
            pass
    return result
