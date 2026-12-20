"""NeXroll prerolls: when they apply, the /plugin/intros request and answer, and the play loop."""

import io
import json
import unittest
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlsplit

from resources.lib.silo import prerolls

ON = {"prerolls": True, "nexroll_url": "http://nexroll.lan:9393/", "nexroll_api_key": ""}
MOVIE = {"content_id": "movie:1", "type": "movie", "title": "Example",
         "genres": ["Action", {"name": "Science Fiction"}, "Action", "", {"name": "Drama, Romance"}]}
ANSWER = {"Items": [{"Path": "/media/Intros/Studio.mkv", "Name": "Studio",
                     "StreamUrl": "http://nexroll.lan:9393/plugin/stream?p=a&e=1&t=x", "Version": "1"},
                    {"Path": "/media/Intros/Dolby.mkv", "Name": "Dolby", "StreamUrl": "/plugin/stream?p=b&e=1&t=y"}],
          "TotalRecordCount": 2, "Mode": "sequential", "Exact": True}


class WantedTests(unittest.TestCase):
    def test_a_movie_from_the_beginning_gets_prerolls(self):
        self.assertTrue(prerolls.wanted(ON, MOVIE, 0.0))

    def test_off_or_without_a_usable_address_never(self):
        self.assertFalse(prerolls.wanted(dict(ON, prerolls=False), MOVIE, 0.0))
        for url in ("", "nexroll.lan:9393", "ftp://nexroll.lan", "http://"):
            with self.subTest(url=url):
                self.assertFalse(prerolls.wanted(dict(ON, nexroll_url=url), MOVIE, 0.0))

    def test_episodes_extras_resumes_switches_and_parties_never(self):
        for kind in ("episode", "extra"):
            self.assertFalse(prerolls.wanted(ON, dict(MOVIE, type=kind), 0.0))
        self.assertFalse(prerolls.wanted(ON, MOVIE, 125.0))
        self.assertFalse(prerolls.wanted(ON, MOVIE, None))  # A multi-part resume.
        self.assertFalse(prerolls.wanted(ON, MOVIE, 0.0, start_at=0.0))
        self.assertFalse(prerolls.wanted(ON, MOVIE, 0.0, party=object()))
        self.assertFalse(prerolls.wanted(ON, MOVIE, 0.0, transition=object()))


class RequestTests(unittest.TestCase):
    def test_request_names_the_movie_genres_and_this_client(self):
        url, headers = prerolls.intros_request(ON["nexroll_url"], MOVIE, " key ", "Theater", "1.2.0")
        parts = urlsplit(url)
        self.assertEqual(parts.netloc + parts.path, "nexroll.lan:9393/plugin/intros")
        self.assertEqual(parse_qs(parts.query), {"media_type": ["Movie"],
                                                 "genres": ["Action,Science Fiction,Drama  Romance"]})
        self.assertEqual(headers["X-Plugin-Server-Type"], "Silo")
        self.assertEqual(headers["X-Plugin-Server-Name"], "Founders Theater on Theater")
        self.assertEqual(headers["X-Plugin-Server-Version"], "1.2.0")
        self.assertEqual(headers["X-Api-Key"], "key")

    def test_no_key_and_no_genres_send_neither(self):
        url, headers = prerolls.intros_request(ON["nexroll_url"], {"type": "movie"})
        self.assertEqual(parse_qs(urlsplit(url).query), {"media_type": ["Movie"]})
        self.assertNotIn("X-Api-Key", headers)

    def test_answer_keeps_play_order_and_resolves_relative_links(self):
        self.assertEqual(prerolls.parse_intros(ANSWER, ON["nexroll_url"]), [
            ("Studio", "http://nexroll.lan:9393/plugin/stream?p=a&e=1&t=x"),
            ("Dolby", "http://nexroll.lan:9393/plugin/stream?p=b&e=1&t=y")])

    def test_malformed_answers_and_entries_are_ignored(self):
        for answer in (None, [], {"Items": None}, {"Items": "x"}):
            self.assertEqual(prerolls.parse_intros(answer, ON["nexroll_url"]), [])
        answer = {"Items": [None, {"Name": "No link"}, {"StreamUrl": 5}, {"StreamUrl": "javascript:alert(1)"},
                            {"StreamUrl": "/plugin/stream?p=c"}]}
        self.assertEqual(prerolls.parse_intros(answer, ON["nexroll_url"]),
                         [("Preroll", "http://nexroll.lan:9393/plugin/stream?p=c")])

    def test_answer_is_capped(self):
        answer = {"Items": [{"StreamUrl": "/s?{}".format(n)} for n in range(50)]}
        self.assertEqual(len(prerolls.parse_intros(answer, ON["nexroll_url"])), prerolls.MAX_PREROLLS)

    def test_fetch_reads_the_answer_and_any_failure_is_no_prerolls(self):
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value = io.BytesIO(json.dumps(ANSWER).encode())
        self.assertEqual(len(prerolls.fetch(ON["nexroll_url"], MOVIE, opener=opener)), 2)
        request = opener.open.call_args.args[0]
        self.assertEqual(opener.open.call_args.kwargs["timeout"], prerolls.FETCH_TIMEOUT)
        self.assertTrue(request.full_url.startswith("http://nexroll.lan:9393/plugin/intros?"))
        log = MagicMock()
        opener.open.side_effect = OSError("refused")
        self.assertEqual(prerolls.fetch(ON["nexroll_url"], MOVIE, opener=opener, log=log), [])
        log.assert_called_once_with("prerolls_unavailable", "OSError")
        opener.open.side_effect = None
        opener.open.return_value.__enter__.return_value = io.BytesIO(b"<html>")
        self.assertEqual(prerolls.fetch(ON["nexroll_url"], MOVIE, opener=opener), [])


class FakePlaylist:
    def __init__(self):
        self.items, self.position, self.cleared = [], -1, 0

    def clear(self):
        self.items, self.position, self.cleared = [], -1, self.cleared + 1

    def unshuffle(self):
        pass

    def add(self, url, listitem):
        self.items.append(url)

    def getposition(self):
        return self.position


class FakePlayer(prerolls.PrerollState):
    """Plays a Kodi playlist with a scripted outcome per item, as Kodi reports it.

    "end", "stop" (after it showed), "fail" (Kodi stops an item that cannot
    open), "error", "early_stop" (stopped before Kodi announced the first
    item, so nothing plays), "stale" (a late stop of what played before, then
    the item ends) or "hang".
    """

    def __init__(self, outcomes):
        self.outcomes, self.played, self.starts, self.stops, self.playing = list(outcomes), [], [], 0, False

    def isPlaying(self):
        return self.playing

    def play(self, playlist, startpos=0):
        self.starts.append(startpos)
        self.playing = True
        for index in range(startpos, len(playlist.items)):
            outcome = self.outcomes.pop(0)
            if outcome in ("early_stop", "stale"):
                self.onPlayBackStopped()
                if outcome == "early_stop":
                    self.playing = False
                    return
            playlist.position = index
            self.played.append(playlist.items[index])
            self.onPlayBackStarted()
            if outcome in ("fail", "error"):
                self.playing = False
                (self.onPlayBackStopped if outcome == "fail" else self.onPlayBackError)()
                return
            if outcome == "hang":
                return
            self.onAVStarted()
            if outcome == "stop":
                self.playing = False
                self.onPlayBackStopped()
                return
            playlist.position = index + 1 if index + 1 < len(playlist.items) else -1
            self.onPlayBackEnded()
        self.playing = False

    def stop(self):
        self.stops += 1
        self.playing = False
        self.onPlayBackStopped()


class Monitor:
    def __init__(self, abort_after=None):
        self.waits, self.abort_after = 0, abort_after

    def waitForAbort(self, seconds):
        self.waits += 1
        return self.abort_after is not None and self.waits > self.abort_after


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        self.now += 1.0
        return self.now


ROLLS = [("Studio", "http://n/1"), ("Dolby", "http://n/2"), ("Trailer", "http://n/3")]


class PlayTests(unittest.TestCase):
    def play(self, player, monitor=None, there=False):
        self.playlist, self.log, self.checked = FakePlaylist(), MagicMock(), []

        def reachable(url):
            self.checked.append(url)
            return there

        return prerolls.play(ROLLS, player, monitor or Monitor(), self.playlist, lambda name, url: name,
                             log=self.log, clock=Clock(), reachable=reachable)

    def events(self):
        return [call.args[0] for call in self.log.call_args_list]

    def test_every_preroll_plays_in_order_from_one_playlist(self):
        player = FakePlayer(["end", "end", "end"])
        self.assertEqual(self.play(player), "done")
        self.assertEqual(player.played, [url for _name, url in ROLLS])
        self.assertEqual(player.starts, [0])
        self.assertEqual(self.playlist.cleared, 2)  # Before and after: nothing queued for the movie.

    def test_stop_on_a_preroll_stops_the_rest_and_the_movie(self):
        player = FakePlayer(["end", "stop"])
        self.assertEqual(self.play(player), "stopped")
        self.assertEqual(len(player.played), 2)
        self.assertEqual(self.checked, [])

    def test_a_preroll_that_cannot_open_is_skipped(self):
        for failure in ("fail", "error"):
            player = FakePlayer(["end", failure, "end"])
            self.assertEqual(self.play(player), "done")
            self.assertEqual(player.starts, [0, 2])
            self.assertEqual(self.checked, ["http://n/2"])
            self.assertIn("preroll_failed", self.events())

    def test_a_stop_as_a_preroll_opens_is_the_viewer_when_it_is_there(self):
        player = FakePlayer(["end", "fail", "end"])
        self.assertEqual(self.play(player, there=True), "stopped")
        self.assertEqual(player.starts, [0])

    def test_stop_while_the_first_preroll_opens_stops_the_rest_and_the_movie(self):
        player = FakePlayer(["early_stop"])
        self.assertEqual(self.play(player, there=True), "stopped")
        self.assertEqual(self.checked, ["http://n/1"])

    def test_a_first_preroll_that_cannot_open_before_kodi_announces_it_is_skipped(self):
        player = FakePlayer(["early_stop", "end", "end"])
        self.assertEqual(self.play(player), "done")
        self.assertEqual(player.starts, [0, 1])

    def test_a_preroll_that_never_starts_ends_the_prerolls(self):
        player = FakePlayer(["end", "hang"])
        self.assertEqual(self.play(player), "done")
        self.assertEqual(player.stops, 1)
        self.assertEqual(len(player.played), 2)
        self.assertIn("preroll_timeout", self.events())
        self.assertEqual(self.playlist.cleared, 2)

    def test_a_late_stop_from_what_played_before_does_not_stop_ours(self):
        player = FakePlayer(["stale", "end", "end"])
        self.assertEqual(self.play(player), "done")
        self.assertEqual(len(player.played), 3)

    def test_kodi_exiting_aborts(self):
        self.assertEqual(self.play(FakePlayer(["hang"]), Monitor(abort_after=2)), "aborted")

    def test_a_late_end_of_what_played_before_is_not_ours(self):
        playlist = FakePlaylist()
        player = FakePlayer([])
        player.reset(playlist)
        player.onPlayBackEnded()
        player.onPlayBackStopped()
        self.assertFalse(player.finished)
        playlist.position = 0
        player.onPlayBackStarted()
        player.onAVStarted()
        playlist.position = -1
        player.onPlayBackEnded()
        self.assertTrue(player.finished)
        self.assertFalse(player.stopped)

    def test_a_late_stop_is_forgotten_once_ours_starts(self):
        player = FakePlayer([])
        player.reset(FakePlaylist())
        player.onPlayBackStopped()
        self.assertTrue(player.early_stop)
        player.onPlayBackStarted()
        self.assertFalse(player.early_stop)

    def test_a_playlist_that_wraps_around_counts_as_finished(self):
        playlist = FakePlaylist()
        player = FakePlayer([])
        player.reset(playlist)
        playlist.position = 1
        player.onPlayBackStarted()
        player.onAVStarted()
        playlist.position = 0
        player.onPlayBackEnded()
        self.assertTrue(player.finished)


class ReachableTests(unittest.TestCase):
    def opener(self, status=None, error=None):
        response = MagicMock(status=status)
        response.__enter__.return_value = response
        opener = MagicMock()
        if error:
            opener.open.side_effect = error
        else:
            opener.open.return_value = response
        return opener

    def test_reachable_asks_for_one_byte(self):
        opener = self.opener(206)
        self.assertTrue(prerolls.reachable("http://n/1", opener=opener))
        request = opener.open.call_args.args[0]
        self.assertEqual(request.get_header("Range"), "bytes=0-0")

    def test_missing_or_unreachable_is_not_reachable(self):
        self.assertFalse(prerolls.reachable("http://n/1", opener=self.opener(error=OSError("refused"))))
        self.assertFalse(prerolls.reachable("http://n/1", opener=self.opener(404)))


if __name__ == "__main__":
    unittest.main()
