"""Profile-bound Silo events. Frames invalidate data, only REST responses fill the UI."""

import json
import re
import threading
import time
from urllib.parse import urlsplit, urlunsplit

from . import inbox, wsclient
from .api import ApiError

PROTOCOL = "silo.events.v2"
HOME_CHANNELS = ("user_state", "catalog")


def changes(raw, profile, channels):
    """Return (Home, inbox) invalidations, including reconciliation on reconnect."""
    try:
        frame = json.loads(raw)
    except (TypeError, ValueError):
        return False, False
    if not isinstance(frame, dict):
        return False, False
    channel, kind = frame.get("channel"), frame.get("type")
    if kind == "subscribed":
        return any(key in channels for key in HOME_CHANNELS), "notifications" in channels
    if channel not in channels:
        return False, False
    data = frame.get("data")
    if isinstance(data, dict) and data.get("profile_id") is not None and str(data["profile_id"]) != profile:
        return False, False
    if channel == "notifications" and (kind == "snapshot" or
            (kind == "event" and frame.get("event") in ("notification.created", "notification.read"))):
        return False, True
    if kind == "event":
        if channel == "catalog":
            return True, False
        if channel == "user_state" and frame.get("event") == "user_state.changed" and isinstance(data, dict):
            return str(data.get("profile_id")) == profile, False
    return False, False


def channels_for(caps, notifications):
    if caps.get("allowed") is not True or caps.get("state") != "available":
        return []
    wanted = HOME_CHANNELS + (("notifications",) if notifications else ())
    return [key for key in wanted if key in (caps.get("channels") or [])][:caps.get("max_requested_channels")]


class LiveFeed:
    """One reader per open Home window. Always reconnect with a fresh ticket."""

    def __init__(self, client, notify, connect=wsclient.connect):
        self.client = client.background_client()
        self.profile = str(client.store.get("profile_id") or "")
        self.notify = notify
        self.connect = connect
        self.closed = threading.Event()
        self.socket = None
        self.notifications = False
        self._lock = threading.Lock()
        self._timer = None
        self._dirty = (False, False)

    def start(self):
        worker = threading.Thread(target=self.run, name="silo-home-events", daemon=True)
        worker.start()
        return worker

    def current(self):
        return not self.closed.is_set() and self.client.scope_current()

    def close(self):
        self.closed.set()
        with self._lock:
            if self._timer:
                self._timer.cancel()
        sock = self.socket
        if sock:
            sock.close()

    def queue(self, home, notifications):
        if not (home or notifications):
            return
        with self._lock:
            if self.closed.is_set():
                return
            self._dirty = (home or self._dirty[0], notifications or self._dirty[1])
            if not self._timer:
                self._timer = threading.Timer(0.65, self._flush)
                self._timer.daemon = True
                self._timer.start()

    def _flush(self):
        with self._lock:
            dirty, self._dirty = self._dirty, (False, False)
            self._timer = None
        if self.current():
            self.notify(*dirty)

    def run(self):
        if not self.profile:
            return
        delay = 1
        while self.current():
            try:
                if not self.notifications:
                    try:
                        self.notifications = inbox.available(self.client)
                    except (ApiError, OSError, ValueError, AttributeError):
                        pass
                    self.queue(False, self.notifications)
                caps = self.client.request("GET", "/events/capabilities")
                channels = channels_for(caps, self.notifications)
                if not channels or not self.current():
                    return
                opened = time.monotonic()
                self.listen(channels)
            except ApiError as error:
                if error.status in (401, 403, 404, 405, 501):
                    return
            except (OSError, ValueError, AttributeError, TypeError, wsclient.WebSocketError):
                pass
            if self.socket:
                self.socket.close()
                self.socket = None
                if time.monotonic() - opened > 30:
                    delay = 1
            if self.closed.wait(delay):
                return
            delay = min(60, delay * 2)

    def listen(self, channels):
        minted = time.monotonic()
        proof = self.client.request("POST", "/events/ws-ticket")
        ticket = proof.get("ticket")
        if (proof.get("protocol") != PROTOCOL or not isinstance(ticket, str)
                or not re.fullmatch(r"[a-zA-Z0-9._~-]+", ticket)
                or time.monotonic() - minted >= proof.get("expires_in", 0) or not self.current()):
            return
        parts = urlsplit(self.client.server_url)
        url = urlunsplit(("wss" if parts.scheme == "https" else "ws", parts.netloc,
                          parts.path.rstrip("/") + "/api/v2/events/ws", "channels=" + ",".join(channels), ""))
        self.socket = self.connect(url, [PROTOCOL, "silo.ticket." + ticket])
        while self.current():
            raw = self.socket.recv()
            if self.current():
                self.queue(*changes(raw, self.profile, channels))
