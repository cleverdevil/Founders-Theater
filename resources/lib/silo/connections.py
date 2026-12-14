"""Short-lived HTTP connections for the Silo API. Each request owns its socket until fully read."""

from contextlib import contextmanager
import http.client
import select
import threading
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import getproxies, proxy_bypass


class ConnectionPool:
    """Bound idle sockets per client. Keep urllib's system proxy handling when configured."""

    def __init__(self, fallback):
        self._fallback = fallback
        self._proxies = getproxies()
        self._lock = threading.Lock()
        self._idle = []
        self._closed = False

    def close(self):
        with self._lock:
            self._closed = True
            for _, _, connection in self._idle:
                connection.close()
            self._idle.clear()

    def _take(self, origin):
        now = time.monotonic()
        with self._lock:
            for index in reversed(range(len(self._idle))):
                key, expires, conn = self._idle[index]
                if key != origin and now < expires:
                    continue
                self._idle.pop(index)
                # A peer may have sent FIN while idle. Never write another request to it.
                try:
                    if now < expires and conn.sock and not select.select([conn.sock], [], [], 0)[0]:
                        return conn
                except (OSError, ValueError):
                    pass
                conn.close()

    @contextmanager
    def open(self, request, timeout):
        parts = urlsplit(request.full_url)
        if parts.scheme in self._proxies and not proxy_bypass(parts.netloc):
            try:
                response = self._fallback.open(request, timeout=timeout)
            except HTTPError as error:
                response = error
            with response:
                yield response
            return

        origin = (parts.scheme, parts.hostname, parts.port)
        connection = self._take(origin)
        method = request.get_method()
        for attempt in range(2):
            reused = connection is not None
            if not reused:
                factory = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
                connection = factory(parts.hostname, parts.port, timeout=timeout)
            try:
                connection.request(method, request.selector or "/", request.data, dict(request.header_items()))
                response = connection.getresponse()
                break
            except (OSError, http.client.HTTPException, ValueError) as error:
                connection.close()
                # Only replay a read if a reused socket closed before any response headers.
                if (attempt or not reused or method != "GET" or
                        not isinstance(error, (http.client.RemoteDisconnected, ConnectionError))):
                    raise
                connection = None
        try:
            with response:
                yield response
                if response.isclosed() and not response.will_close and connection.sock is not None:
                    with self._lock:
                        if not self._closed and len(self._idle) < 4:
                            self._idle.append((origin, time.monotonic() + 15, connection))
                            connection = None
        finally:
            if connection is not None:
                connection.close()
