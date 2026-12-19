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


def play(rolls, player, monitor, listitem_factory, log=None, clock=time.monotonic):
    """Play ``rolls`` one after another; "done", "stopped" (by the viewer) or "aborted".

    ``player`` is a PrerollPlayer: Kodi's callbacks set its flags. A preroll
    that fails or does not start in time is skipped. Stop on any preroll stops
    the movie too, as in Silo's other apps and Jellyfin.
    """
    for name, url in rolls:
        player.reset()
        player.play(url, listitem_factory(name, url))
        opened_at = clock()
        deadline = opened_at + START_TIMEOUT
        while not player.finished:
            if monitor.waitForAbort(0.2):
                return "aborted"
            if player.early_stop and clock() - opened_at >= EARLY_STOP_SECONDS and not player.isPlaying():
                # Stopped before Kodi announced the preroll: nothing is playing, so it was the viewer.
                player.stopped = player.finished = True
                break
            if not player.started and clock() >= deadline:
                if log is not None:
                    log("preroll_timeout")
                player.stop()
                break
        if player.stopped:
            return "stopped"
        if player.failed and log is not None:
            log("preroll_failed")
    return "done"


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
    outcome = play(rolls, PrerollPlayer(), xbmc.Monitor(), listitem, log=log)
    log("prerolls_" + outcome)
    return outcome == "done"


class PrerollState:
    """Flags Kodi's player callbacks set; PrerollPlayer mixes this into xbmc.Player."""

    started = finished = stopped = failed = False
    # Kodi reports the end of whatever played before (theme music) late; until
    # our preroll announces itself (onPlayBackStarted, before any display mode
    # switch), an end is not ours. A stop in that window is remembered and
    # counts once Kodi confirms nothing is playing.
    opening = early_stop = False

    def reset(self):
        self.started = self.finished = self.stopped = self.failed = self.early_stop = False
        self.opening = True

    def onPlayBackStarted(self):
        self.opening = False

    def onAVStarted(self):
        self.opening = False
        self.started = True

    def onPlayBackStopped(self):
        if self.opening:
            self.early_stop = True
        else:
            self.stopped = self.finished = True

    def onPlayBackEnded(self):
        if not self.opening:
            self.finished = True

    def onPlayBackError(self):
        self.failed = self.finished = True
