"""Scripted Silo event and inbox traffic. No server, signed URLs or Kodi are needed."""

import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from resources.lib.silo import inbox, live_home
from resources.lib.silo.api import SiloClient

CHANNELS = ["user_state", "catalog", "notifications"]
ROW = {"id": "n/2", "type": "episode_available", "series_title": "A series", "profile_id": "p",
       "episode_id": "e1", "episode_title": "First", "season_number": 2, "episode_number": 1,
       "created_at": "2026-03-01T10:00:00Z", "read_at": None}


def make_client():
    client = Mock(server_url="https://silo.invalid/base")
    client.store = {"profile_id": "p"}
    client.background_client.return_value = client
    client.scope_current.return_value = True
    client.image_url.return_value = ""
    return client


class LiveTests(unittest.TestCase):
    def test_subscribed_reconciles_every_supported_channel_and_only_this_profile_can_invalidate_home(self):
        def changed(**frame):
            return live_home.changes(json.dumps(frame), "p", CHANNELS)

        self.assertEqual(changed(type="subscribed"), (True, True))
        self.assertEqual(changed(type="snapshot", channel="notifications"), (False, True))
        self.assertEqual(changed(type="event", channel="catalog"), (True, False))
        self.assertEqual(changed(type="event", channel="notifications", event="notification.read"), (False, True))
        for profile in ("p", "other", None):
            data = {"profile_id": profile, "change": "progress"}
            self.assertEqual(changed(type="event", channel="user_state", event="user_state.changed", data=data),
                             (profile == "p", False))
        self.assertEqual(changed(type="event", channel="notifications", event="notification.created",
                                 data={"profile_id": "other"}), (False, False))
        for raw in ("{}", "bad", "null", "[]"):
            self.assertEqual(live_home.changes(raw, "p", CHANNELS), (False, False))

    def test_discovery_only_subscribes_to_permitted_channels(self):
        caps = {"state": "available", "allowed": True, "channels": CHANNELS, "max_requested_channels": 3}
        self.assertEqual(live_home.channels_for(caps, True), CHANNELS)
        self.assertEqual(live_home.channels_for(caps, False), CHANNELS[:2])
        self.assertEqual(live_home.channels_for(dict(caps, allowed=False), True), [])
        self.assertEqual(live_home.channels_for(dict(caps, max_requested_channels=1), True), CHANNELS[:1])
        self.assertEqual(live_home.channels_for(dict(caps, channels=["monitor"]), True), [])

    def test_ticket_and_profile_are_bound_to_this_connection_and_close_fences_late_frames(self):
        client, connect, notify = make_client(), Mock(), Mock()
        client.request.return_value = {"ticket": "one.use", "protocol": "silo.events.v2", "expires_in": 30}
        feed = live_home.LiveFeed(client, notify, connect)
        sock = connect.return_value

        def receive():
            feed.close()
            return '{"type":"event","channel":"catalog"}'

        sock.recv.side_effect = receive
        feed.listen(CHANNELS)
        connect.assert_called_once_with("wss://silo.invalid/base/api/v2/events/ws?channels=user_state,catalog,notifications",
                                        ["silo.events.v2", "silo.ticket.one.use"])
        sock.close.assert_called_once()
        notify.assert_not_called()
        self.assertIsNone(feed._timer)

    def test_unsafe_or_expired_proof_never_opens_a_socket(self):
        client, connect = make_client(), Mock()
        feed = live_home.LiveFeed(client, Mock(), connect)
        proof = {"ticket": "one", "protocol": "silo.events.v2", "expires_in": 30}
        for change in ({"ticket": "invalid proof"}, {"protocol": "other"}, {"expires_in": 0}):
            client.request.return_value = dict(proof, **change)
            feed.listen(CHANNELS)
        connect.assert_not_called()

    def test_coalesces_bursts_and_drops_work_after_profile_change(self):
        client, notify = make_client(), Mock()
        feed = live_home.LiveFeed(client, notify)
        with patch.object(live_home.threading, "Timer") as timer:
            feed.queue(True, False)
            feed.queue(True, True)
            timer.return_value.start.assert_called_once()
            feed._flush()
            notify.assert_called_once_with(True, True)
            feed.queue(True, False)
            client.scope_current.return_value = False
            feed._flush()
            notify.assert_called_once()
            feed.close()


class InboxTests(unittest.TestCase):
    def test_page_filters_profile_and_preserves_cutoff_and_cursor(self):
        client = make_client()
        client.request.return_value = {"items": [ROW, dict(ROW, profile_id="x")], "read_cutoff": "cutoff",
                                       "page": {"has_more": True, "next_cursor": "next"}}
        self.assertEqual(inbox.page(client, True, "first"), ([ROW], "cutoff", "next"))
        client.request.assert_called_once_with("GET", "/notifications",
                                               params={"cursor": "first", "limit": 40, "status": "unread"})
        self.assertEqual(inbox.describe(ROW), ("●  A series", "S2E1 · First · 2026-03-01"))
        self.assertEqual(inbox.describe({"type": "future_type", "read_at": "now"}), ("Future type", ""))

    def test_marking_a_single_row_and_mark_all_are_profile_and_snapshot_scoped(self):
        client = make_client()
        inbox.mark_read(client, dict(ROW, read_at="now"))
        inbox.mark_read(client, dict(ROW, profile_id="another"))
        inbox.mark_all(client, "")
        client.request.assert_not_called()
        inbox.mark_read(client, ROW)
        client.request.assert_called_once_with("POST", "/notifications/n%2F2/read")
        inbox.mark_all(client, "opaque")
        client.request.assert_called_with("POST", "/notifications/read-all", {"through": "opaque"})

    def test_opening_an_episode_marks_only_it_and_back_does_not_read_the_rest(self):
        app = Mock()
        app.guard.side_effect = lambda callback: callback()
        app.client = make_client()
        app.client.request.side_effect = [{"items": [ROW], "read_cutoff": "old"}, None,
                                          {"items": [dict(ROW, read_at="now")]}]
        app.dialog.select.side_effect = [2, -1]
        with patch.dict("sys.modules", {"xbmcgui": SimpleNamespace(ListItem=Mock())}):
            inbox.open_inbox(app)
        app.open_item.assert_called_once_with({"content_id": "e1"})
        writes = [c.args for c in app.client.request.call_args_list if c.args[0] == "POST"]
        self.assertEqual(writes, [("POST", "/notifications/n%2F2/read")])

    def test_available_requires_the_profile_in_app_channel(self):
        client = make_client()
        for enabled in (False, True):
            client.request.return_value = {"allowed": True, "state": "available", "in_app": {"enabled": enabled}}
            self.assertEqual(inbox.available(client), enabled)

    def test_profile_avatar_path_is_resolved_for_kodi_without_bearer_headers(self):
        def send(*args):
            return 200, {}, {"items": [{"avatar_url": "/profile-avatars/farm-cow.png"}]}
        client = SiloClient("https://silo.invalid/base", {}, send)
        client.store["access_token"] = "mock"
        self.assertEqual(client.profiles()["items"][0]["avatar_url"], "https://silo.invalid/profile-avatars/farm-cow.png")
