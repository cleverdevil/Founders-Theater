"""Manual speed tests and automatic bandwidth recovery between playbacks.

Runs the shared speed test (bandwidth_probe.py) against this server, reports
the result as a manual test, and offers to clear a limit the server learned
after buffering on this connection.
"""

import threading
import time
from types import SimpleNamespace
from urllib.parse import urlsplit
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener

from . import bandwidth_probe as probe
from .api import ApiError, _NoRedirect


def _opener(client):
    """open_url for BandwidthProbe: Silo's sign-in only when asked, no redirects."""
    opener = build_opener(_NoRedirect())

    def origin(value):
        parts = urlsplit(value)
        return parts.scheme.lower(), parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)

    def open_url(url, authenticated):
        if urlsplit(url).scheme not in ("http", "https"):
            raise ValueError("Invalid probe URL")
        # Never send the sign-in to another host, whatever the server advertises.
        authenticated = authenticated and origin(url) == origin(client.server_url)
        headers = client.headers() if authenticated else {"User-Agent": getattr(client, "user_agent", "Silo")}
        headers.update({"Accept": "application/octet-stream", "Cache-Control": "no-store"})
        try:
            response = opener.open(Request(url, headers=headers, method="GET"), timeout=30)
            open_url.receipt = response.headers.get("Silo-Connection-Receipt")
            return SimpleNamespace(status=response.status, headers=response.headers,
                                   read=response.read, close=response.close)
        except HTTPError as error:
            return SimpleNamespace(status=error.code, headers=error.headers, read=error.read, close=error.close)
    open_url.receipt = None
    return open_url


def _report(client, result, opener, manual=False):
    body = probe.report_body(result, "other", manual=manual)
    if opener.receipt:
        body["connection_receipt"] = opener.receipt
    client.request("POST", probe.RESULTS_PATH, body)


def _mbps(kbps):
    return "{:.0f} Mbps".format(kbps / 1000.0) if kbps >= 10000 else "{:.1f} Mbps".format(kbps / 1000.0)


def test_connection_speed(application):
    """Measure the connection to Silo and tell the viewer; never raises for network trouble."""
    recovery = getattr(application, "bandwidth", None)
    if recovery and recovery.metered():
        application.dialog.ok("Test connection speed", "Speed tests are off on a metered connection.")
        return
    if recovery:
        recovery.suspend()
    try:
        _manual_test(application)
    finally:
        if recovery:
            recovery.check()


def _manual_test(application):
    import xbmcgui

    client, dialog = application.client, application.dialog
    try:
        capabilities = client.request("GET", "/playback/capabilities")
    except (ApiError, OSError):
        dialog.ok("Test connection speed", "Silo could not be reached.")
        return
    target = probe.ProbeTarget.from_capabilities(capabilities or {}, client.server_url) \
        if probe.CONNECTION_SPEED_FEATURE in (capabilities or {}).get("features", []) else None
    if target is None:
        dialog.ok("Test connection speed", "This Silo server does not offer a speed test.")
        return
    progress = xbmcgui.DialogProgress()
    progress.create("Test connection speed", "Measuring the connection to your Silo server…")
    started = time.monotonic()

    def cancelled():
        progress.update(min(99, int((time.monotonic() - started) * 100 / (probe.ACCURATE.max_ms / 1000.0))))
        return progress.iscanceled()

    try:
        opener = _opener(client)
        outcome = probe.BandwidthProbe().measure(
            probe.ACCURATE, target.target_kbps, opener,
            probe.probe_download_url(target.url, probe.ACCURATE), cancelled=cancelled)
    except (URLError, OSError):
        outcome = None
    finally:
        progress.close()
    if outcome is None or outcome.kind != probe.MEASURED:
        if outcome is not None and outcome.kind == probe.RATE_LIMITED:
            dialog.ok("Test connection speed", "Silo is busy. Try again in {} seconds.".format(
                int(outcome.retry_after_seconds or probe.DEFAULT_RETRY_AFTER_SECONDS)))
        elif not progress.iscanceled():
            dialog.ok("Test connection speed", "The speed test did not finish. Try again.")
        return
    result = outcome.result
    try:
        _report(client, result, opener, manual=True)
    except (ApiError, OSError):
        pass  # The measurement still stands for this answer.
    message = "Your connection to Silo: {}{}.".format("at least " if result.lower_bound else "", _mbps(result.kbps))
    try:
        connection = client.request("GET", probe.CONNECTION_PATH)
    except (ApiError, OSError):
        connection = None
    limit = (connection or {}).get("learned_limit") if isinstance(connection, dict) else None
    if isinstance(limit, dict) and isinstance(limit.get("kbps"), (int, float)):
        if dialog.yesno("Test connection speed", message + "\n\nSilo limited quality to {} after buffering on "
                        "this connection. Clear that limit?".format(_mbps(limit["kbps"])),
                        nolabel="Keep", yeslabel="Clear"):
            try:
                client.request("DELETE", probe.LEARNED_LIMIT_PATH)
            except (ApiError, OSError):
                dialog.ok("Test connection speed", "Silo could not clear the limit. Try again later.")
        return
    dialog.ok("Test connection speed", message)


class ConnectionRecovery:
    """Check Silo's device reading on sign-in and after playback, never during a stream.

    Only the server can lift a learned limit. A retest is one quick measurement at the
    time it specifies, even if a previous slow reading would normally suppress the test.
    """

    def __init__(self, client, busy, metered, now=time.time, mono=time.monotonic):
        self.client = client.background_client()
        self.busy, self.metered = busy, metered
        self.now, self.mono = now, mono
        self._lock = threading.RLock()
        self._timer = None
        self._generation = 0
        self._quiet_until = 0
        self._last_retest = None
        self._snapshot = None
        self._limits = probe.RateLimits(lambda: int(self.mono() * 1000))

    def suspend(self):
        with self._lock:
            self._generation += 1
            if self._timer:
                self._timer.cancel()
                self._timer = None

    def playback_starting(self):
        self.suspend()
        self._quiet_until = self.mono() + probe.PLAYBACK_START_QUIET_MS / 1000
        if not self.client.scope_current() or self.metered() or self._snapshot is None:
            return None
        installation, target, readings = self._snapshot
        estimate = probe.fresh_estimate_kbps(readings, target.lifetime_ms, int(self.now() * 1000))
        return (installation, estimate) if estimate else None

    def check(self):
        self.suspend()
        self._schedule(self._generation, 0, self._read)

    def _active(self, generation):
        return generation == self._generation and self.client.scope_current()

    def _schedule(self, generation, delay, callback, *args):
        def run():
            try:
                if self._active(generation):
                    callback(generation, *args)
            except (ApiError, OSError, RuntimeError, TypeError, ValueError, AttributeError, OverflowError):
                pass  # Discovery or a test failing must never prevent playback.

        with self._lock:
            if generation == self._generation:
                self._timer = threading.Timer(delay, run)
                self._timer.daemon = True
                self._timer.start()

    def _read(self, generation):
        caps = self.client.playback_capability()
        if not self._active(generation) or self.metered() or caps.get("allowed") is not True:
            return
        target = probe.ProbeTarget.from_capabilities(caps, self.client.server_url)
        if not target:
            self._snapshot = None
            return
        data = self.client.request("GET", probe.CONNECTION_PATH)
        if not self._active(generation) or not isinstance(data, dict):
            return
        now = int(self.now() * 1000)
        readings = probe.Readings.from_connection(data, now)
        self._snapshot = (caps.get("installation_id"), target, readings)
        if not target.automatic or self._limits.wait_ms(self.client.server_url):
            return
        due = probe.parse_rfc3339_ms(data.get("retest_after"))
        if due is not None and "connection_recovery_v1" in caps.get("features", []):
            if due == self._last_retest:
                return
            if due > now:
                self._schedule(generation, (due - now) / 1000, self._read)
                return
        else:
            due = None
            if readings.learned_limit or probe.automatic_test_blocked(target, readings, now):
                return
        delay = max(probe.PROBE_START_DELAY_MS / 1000, self._quiet_until - self.mono())
        self._schedule(generation, delay, self._measure, target, due)

    def _measure(self, generation, target, due):
        next_check = 0

        def cancelled():
            nonlocal next_check
            if generation != self._generation:
                return True
            # The meter reads in 64 KiB chunks. Limit expensive calls across Kodi's
            # Python boundary while keeping playback-start cancellation immediate.
            now = self.mono()
            if now < next_check:
                return False
            next_check = now + 0.2
            return not self.client.scope_current() or self.metered() or self.busy()

        if not self._active(generation) or self.metered():
            return
        if self.busy():
            # A theme or other Kodi playback is active. Wait locally without polling Silo.
            self._schedule(generation, 15, self._measure, target, due)
            return
        opener = _opener(self.client)
        outcome = probe.BandwidthProbe().measure(
            probe.QUICK, target.target_kbps, opener, probe.probe_download_url(target.url, probe.QUICK),
            cancelled=cancelled)
        if not self._active(generation) or self.metered() or self.busy():
            return
        if due is not None:
            self._last_retest = due
        if outcome.kind == probe.RATE_LIMITED:
            self._limits.hold(self.client.server_url, outcome.retry_after_seconds or probe.DEFAULT_RETRY_AFTER_SECONDS)
        if outcome.kind != probe.MEASURED:
            return
        try:
            _report(self.client, outcome.result, opener)
        except ApiError as error:
            if error.status == 429:
                self._limits.hold(self.client.server_url, probe.parse_retry_after(error.headers.get("Retry-After")))
            if error.status != 0:
                return
        if self._active(generation) and self._snapshot:
            installation, target, readings = self._snapshot
            result = outcome.result
            reading = probe.Reading(result.kbps, int(self.now() * 1000), result.lower_bound)
            self._snapshot = (installation, target, readings.with_probe(reading))
