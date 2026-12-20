"""Prerolls from a NeXroll server before a movie.

NeXroll (https://github.com/JFLXCLOUD/NeXroll) schedules prerolls: studio
intros, trailers, holiday and genre sequences. Its Jellyfin and Emby plugins ask
``GET <server>/plugin/intros?media_type=Movie&genres=...`` as a movie starts and
play what it answers first; Founders Theater asks the same question, so every
NeXroll schedule, sequence and rule applies here unchanged. The answer is
``{"Items": [{"Name", "StreamUrl", ...}]}`` in play order, each ``StreamUrl`` a
signed link NeXroll serves itself, so no shared paths are needed.

Prerolls play only before a movie that starts from the beginning: never
before an episode, a resume, a version switch or a Watch Party. They play in
Kodi's own player before the Silo playback session starts, so Silo sees only
the movie. NeXroll unreachable, or nothing scheduled, and the movie just plays.
"""

import json
import time
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import Request, build_opener

from .api import _NoRedirect

FETCH_TIMEOUT = 4  # seconds; a slow NeXroll must not hold up the movie for long
START_TIMEOUT = 20  # seconds for Kodi to start one preroll before it is skipped
MAX_PREROLLS = 10  # a malformed answer cannot queue an evening of intros
EARLY_STOP_SECONDS = 1.0  # a stop before Kodi announces the preroll counts once nothing plays this long
SERVER_TYPE = "Silo"


def wanted(options, item, start_position, start_at=None, party=None, transition=None):
    """Whether this start gets prerolls: a movie from the beginning, outside a party."""
    if not options.get("prerolls") or not normalize_url(options.get("nexroll_url")):
        return False
    if not isinstance(item, dict) or item.get("type") != "movie":
        return False
    if party is not None or transition is not None or start_at is not None:
        return False
    return start_position is not None and start_position <= 0


def normalize_url(value):
    """``http(s)://host[:port][/path]`` without a trailing slash, or "" when unusable."""
    value = str(value or "").strip().rstrip("/")
    try:
        parts = urlsplit(value)
    except ValueError:
        return ""
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return ""
    return value


def genre_names(item):
    """The item's genre names; the catalog sends names or {"name": ...} objects."""
    names = []
    for genre in (item or {}).get("genres") or []:
        name = genre.get("name") if isinstance(genre, dict) else genre
        name = str(name or "").strip().replace(",", " ")
        if name and name not in names:
            names.append(name)
    return names


def intros_request(base_url, item, api_key="", device_name="", app_version=""):
    """The /plugin/intros request for ``item``: (url, headers)."""
    query = {"media_type": "Movie"}
    genres = genre_names(item)
    if genres:
        query["genres"] = ",".join(genres)
    headers = {"Accept": "application/json", "X-Plugin-Server-Type": SERVER_TYPE,
               "X-Plugin-Server-Name": "Founders Theater" + (" on " + device_name if device_name else ""),
               "X-Plugin-Server-Version": str(app_version or "")}
    if api_key:
        headers["X-Api-Key"] = str(api_key).strip()
    return normalize_url(base_url) + "/plugin/intros?" + urlencode(query), headers


def parse_intros(answer, base_url):
    """[(name, url)] from a /plugin/intros answer, in play order."""
    rolls = []
    items = answer.get("Items") if isinstance(answer, dict) else None
    for entry in items if isinstance(items, list) else []:
        if not isinstance(entry, dict) or not isinstance(entry.get("StreamUrl"), str):
            continue
        url = urljoin(normalize_url(base_url) + "/", entry["StreamUrl"].strip())
        if urlsplit(url).scheme not in ("http", "https"):
            continue
        rolls.append((str(entry.get("Name") or "Preroll")[:200], url))
        if len(rolls) >= MAX_PREROLLS:
            break
    return rolls


def fetch(base_url, item, api_key="", device_name="", app_version="", opener=None, log=None):
    """The prerolls NeXroll schedules for ``item``; [] on any failure."""
    url, headers = intros_request(base_url, item, api_key, device_name, app_version)
    opener = opener or build_opener(_NoRedirect)
    try:
        with opener.open(Request(url, headers=headers), timeout=FETCH_TIMEOUT) as response:
            return parse_intros(json.loads(response.read(1024 * 1024).decode("utf-8")), base_url)
    except Exception as exc:  # Prerolls are optional: the movie plays regardless.
        if log is not None:
            log("prerolls_unavailable", type(exc).__name__)
        return []


def play(rolls, player, monitor, playlist, listitem_factory, log=None, clock=time.monotonic,
         reachable=None):
    """Play ``rolls`` as one Kodi playlist; "done", "stopped" (by the viewer) or "aborted".

    One playlist keeps Kodi on the fullscreen video between prerolls instead of
    dropping back to the details screen. ``player`` is a PrerollPlayer: Kodi's
    callbacks set its flags. Stop on a preroll stops the movie too, as in
    Silo's other apps and Jellyfin. Kodi reports a preroll that cannot open as
    a stop before it shows; ``reachable(url)`` tells the two apart, and a
    preroll that fails is skipped. One that does not start in time ends the
    prerolls and the movie plays.
    """
    playlist.clear()
    playlist.unshuffle()
    for name, url in rolls:
        playlist.add(url, listitem_factory(name, url))
    first = 0
    try:
        while first < len(rolls):
            player.reset(playlist)
            player.play(playlist, startpos=first)
            outcome, failed = _watch(player, monitor, log, clock, first)
            if failed is None:
                return outcome
            failed = min(max(failed, first), len(rolls) - 1)
            if reachable is not None and reachable(rolls[failed][1]):
                return "stopped"  # Stopped as it opened and it is there: the viewer.
            if log is not None:
                log("preroll_failed")
            first = failed + 1
        return "done"
    finally:
        playlist.clear()


def _watch(player, monitor, log, clock, first=0):
    """Follow one playlist run: (outcome, None), or (None, index) of a preroll stopped before it showed."""
    serial, deadline = player.serial, clock() + START_TIMEOUT
    opened_at = clock()
    while True:
        if monitor.waitForAbort(0.2):
            return "aborted", None
        if player.finished:
            return ("stopped" if player.stopped else "done"), None
        if player.item_failed:
            return None, player.position if player.position >= 0 else first
        if player.early_stop and clock() - opened_at >= EARLY_STOP_SECONDS and not player.isPlaying():
            # Stopped before Kodi announced the preroll, and nothing is playing: not a late stop of
            # what played before, so the viewer or a preroll that could not open.
            return None, first
        if player.serial != serial:
            serial, deadline = player.serial, clock() + START_TIMEOUT
        if not player.item_started and clock() >= deadline:
            if log is not None:
                log("preroll_timeout")
            player.finished = True  # Ignore the stop below: the movie plays next.
            player.stop()
            return "done", None


def reachable(url, opener=None):
    """Whether NeXroll still serves ``url``: a stop as a preroll opens is the viewer's only if it is."""
    opener = opener or build_opener(_NoRedirect)
    try:
        request = Request(url, headers={"Range": "bytes=0-0"})
        with opener.open(request, timeout=FETCH_TIMEOUT) as response:
            return response.status < 400
    except Exception:
        return False


def run(options, item, app_version=""):
    """Play NeXroll's prerolls for ``item`` in Kodi; False when the viewer stopped them.

    Call only when ``wanted``. Any failure plays the movie without prerolls.
    """
    import xbmc
    import xbmcgui

    def log(event, detail=None):
        xbmc.log("[Silo] prerolls event=" + event + (" error=" + detail if detail else ""),
                 xbmc.LOGWARNING if detail else xbmc.LOGINFO)

    rolls = fetch(options.get("nexroll_url"), item, options.get("nexroll_api_key", ""),
                  xbmc.getInfoLabel("System.FriendlyName") or "", app_version, log=log)
    if not rolls:
        log("prerolls_none")
        return True

    def listitem(name, url):
        entry = xbmcgui.ListItem(label=name, path=url)
        entry.getVideoInfoTag().setTitle(name)
        entry.setProperty("IsPlayable", "true")
        return entry

    class PrerollPlayer(PrerollState, xbmc.Player):
        pass

    log("prerolls_start count={}".format(len(rolls)))
    outcome = play(rolls, PrerollPlayer(), xbmc.Monitor(), xbmc.PlayList(xbmc.PLAYLIST_VIDEO), listitem,
                   log=log, reachable=reachable)
    log("prerolls_" + outcome)
    return outcome == "done"


class PrerollState:
    """Flags Kodi's player callbacks set; PrerollPlayer mixes this into xbmc.Player.

    Kodi calls onPlayBackEnded after each playlist item, already pointing at
    the next one, and at -1 after the last.
    """

    finished = stopped = item_started = item_failed = False
    position, serial, playlist = -1, 0, None
    # Kodi reports the end of whatever played before (theme music) late; until
    # our first preroll announces itself (onPlayBackStarted, before any display
    # mode switch), an end is not ours. A stop in that window is remembered and
    # counts once Kodi confirms nothing is playing.
    opening = early_stop = False

    def reset(self, playlist=None):
        self.finished = self.stopped = self.item_started = self.item_failed = self.early_stop = False
        self.opening, self.playlist, self.position = True, playlist, -1

    def _playlist_position(self):
        try:
            return self.playlist.getposition() if self.playlist is not None else -1
        except Exception:
            return -1

    def onPlayBackStarted(self):
        # Ours announced itself: a stop seen while it opened was what played before.
        self.opening = self.item_started = self.early_stop = False
        self.position = self._playlist_position()
        self.serial += 1

    def onAVStarted(self):
        self.opening = False
        self.item_started = True

    def onPlayBackStopped(self):
        if self.opening:
            self.early_stop = True
        elif self.item_started:
            self.stopped = self.finished = True
        else:
            self.item_failed = True  # Stopped before it showed: failed to open, or the viewer.

    def onPlayBackEnded(self):
        if self.opening:
            return
        following = self._playlist_position()
        if following < 0 or following <= self.position:
            self.finished = True  # The last preroll ended (or Kodi would wrap around).
        else:
            self.item_started = False
            self.serial += 1

    def onPlayBackError(self):
        self.item_failed = True
