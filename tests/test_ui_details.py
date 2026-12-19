"""The details window with Kodi stubbed: actions, seasons, episodes, zones, skin."""

import importlib
from pathlib import Path
import re
import sys
import threading
import types
import unittest
from unittest.mock import MagicMock, patch
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
SKIN = ROOT / "resources/skins/Default/1080i/SiloDetails.xml"
MEDIA = ROOT / "resources/skins/Default/media"


class FakeWindow:
    def __new__(cls, *args, **kwargs):
        instance = super().__new__(cls)
        instance.properties = {}
        instance.controls = {}
        instance.closed = False
        return instance

    def getControl(self, control_id):
        if control_id not in self.controls:
            self.controls[control_id] = MagicMock()
            self.controls[control_id].getSelectedPosition.return_value = 0
        return self.controls[control_id]

    def setProperty(self, key, value):
        self.properties[key] = value

    def setFocusId(self, control_id):
        self.focus = control_id

    def close(self):
        self.closed = True


class FakeListItem:
    def __init__(self, label="", label2=""):
        self.label, self.label2, self.art, self.properties = label, label2, {}, {}

    def setLabel(self, label):
        self.label = label

    def setLabel2(self, label):
        self.label2 = label

    def setArt(self, art):
        self.art.update(art)

    def setProperty(self, key, value):
        self.properties[key] = value

    def getVideoInfoTag(self):
        return MagicMock()


XBMCGUI = types.SimpleNamespace(WindowXML=FakeWindow, Dialog=MagicMock, ListItem=FakeListItem)
with patch.dict(sys.modules, {"xbmc": types.SimpleNamespace(log=MagicMock(), LOGERROR=4), "xbmcgui": XBMCGUI}):
    ui_common = importlib.import_module("resources.lib.silo.ui_common")
    ui_details = importlib.import_module("resources.lib.silo.ui_details")
    media = importlib.import_module("resources.lib.silo.media")

DetailsWindow = ui_details.DetailsWindow
# Watchlist, Favorite and More close every action row.
MARKS = [107, 108, 109]
UP, DOWN, LEFT, RIGHT = ui_common.ACTION_UP, ui_common.ACTION_DOWN, ui_common.ACTION_LEFT, ui_common.ACTION_RIGHT


def movie_item(position=75, multiple=False):
    versions = [{"file_id": "file-a", "resolution": "2160p", "hdr": True, "file_name": "Example.UHD.mkv"}]
    if multiple:
        versions.append({"file_id": "file-b", "resolution": "1080p", "hdr": False, "file_name": "Example.HD.mkv"})
    return {"content_id": "movie:1", "type": "movie", "title": "Example", "versions": versions,
            "user_data": {"position_seconds": position, "duration_seconds": 7200, "last_file_id": "file-a"}}


def series_item(**extra):
    item = {"content_id": "series:1", "type": "series", "title": "Example Show", "content_rating": "TV-14",
            "overview": "A show.", "play_content_id": "episode:1-2", "play_season_number": 1}
    item.update(extra)
    return item


SEASONS = [
    {"content_id": "season:0", "type": "season", "season_number": 0, "is_specials": True},
    {"content_id": "season:2", "type": "season", "season_number": 2},
    {"content_id": "season:1", "type": "season", "season_number": 1},
]


def episodes_for(season):
    number = season["season_number"]
    return [{"content_id": "episode:{}-{}".format(number, index), "type": "episode", "season_number": number,
             "episode_number": index, "title": "Chapter {}".format(index), "overview": "Episode {}".format(index),
             "air_date": "2024-01-0{}".format(index), "runtime": 42} for index in (1, 2, 3)]


class Action:
    def __init__(self, action_id):
        self.action_id = action_id

    def getId(self):
        return self.action_id


class DetailsWindowTests(unittest.TestCase):
    def test_optional_rows_overlap_and_ignore_results_after_back(self):
        from resources.lib.silo.api import SiloClient

        self.app.client = SiloClient("https://silo.example.invalid", {})
        self.app.box_sets_on.return_value = True
        entered = [threading.Event() for _ in range(3)]
        release = threading.Event()
        workers = []

        def delayed(index, result):
            def read(*args, **kwargs):
                entered[index].set()
                release.wait(4)
                return result
            return read

        self.item_collections.side_effect = delayed(0, {"cards": [{"title": "Films"}]})
        self.app.similar.side_effect = delayed(1, [movie_item()])
        window = self.window(movie_item())
        submit = window.rows.submit
        window.rows.submit = lambda *args: workers.append(submit(*args))
        with patch.object(ui_details.svc_boxsets, "for_item", side_effect=delayed(2, box_set_found())):
            try:
                window.onInit()
                self.assertTrue(all(event.wait(1) for event in entered))
                self.assertTrue(all(worker.is_alive() for worker in workers))
                self.assertIn(ui_details.PLAY, window.focusable_buttons)
                window.close()
            finally:
                release.set()
                for worker in workers:
                    worker.join(2)
        self.assertEqual((window.similar, window.box_set_movies, window.collection_cards), ([], [], []))

    def setUp(self):
        for module in (ui_common, ui_details):
            patcher = patch.object(module, "xbmcgui", XBMCGUI)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.xbmc = types.SimpleNamespace(getCondVisibility=MagicMock(return_value=False), Player=MagicMock())
        patcher = patch.object(ui_details, "xbmc", self.xbmc)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.app = MagicMock()
        self.app.guard.side_effect = lambda callback: callback()
        self.app.image.side_effect = lambda item, kind: ("https://img.example/{}/{}".format(
            item.get("content_id") or item.get("poster_url"), kind))
        self.app.options.return_value = {"file_selection": "ask", "show_plot": True, "resume_behavior": "resume"}
        self.app.resume_seconds.side_effect = media.resume_position
        self.app.is_playable.side_effect = lambda item: item.get("type") in ("movie", "episode")
        self.app.similar.return_value = []
        self.app.episodes.side_effect = episodes_for
        self.app.box_sets_on.return_value = False
        patcher = patch.object(ui_details.svc_browse, "item_collections", return_value=None)  # No collections row.
        self.item_collections = patcher.start()
        self.addCleanup(patcher.stop)

    def window(self, item, children=()):
        window = DetailsWindow("SiloDetails.xml", ".")
        window.application, window.item, window.children = self.app, item, list(children)
        return window

    def series_window(self, **extra):
        window = self.window(series_item(**extra), SEASONS)
        window.onInit()
        return window

    # ---------------------------------------------------- ported behaviour
    def test_detail_refreshes_resume_after_playback(self):
        original = movie_item(0)
        window = self.window(original)
        updated = movie_item(75)
        self.app.play.return_value = "file-a"
        self.app.item_after_playback.return_value = updated
        window.onClick(100)
        self.app.play.assert_called_once_with(original, resume=None, file_id=None, subtitle_index=None)
        self.assertEqual(window.properties["silo.resume_label"], "Resume from 1:15")
        self.assertEqual(window.properties["silo.resume"], "true")
        self.assertEqual(window.properties["silo.play_label"], "Resume 1:15")
        self.assertIs(window.item, updated)
        self.app.refresh_item.assert_not_called()
        self.app.item_after_playback.assert_called_once_with(original, "file-a")

    def test_manual_file_choice_is_visible_and_preserved_after_playback_refresh(self):
        window = self.window(movie_item(multiple=True))
        self.app.choose_file.return_value = "file-b"
        refreshed = movie_item(120, multiple=True)
        self.app.refresh_item.return_value = refreshed
        self.app.item_after_playback.return_value = refreshed
        window.onClick(103)
        self.assertEqual(window.selected_file_id, "file-b")
        self.assertIn("Example.HD.mkv", window.properties["silo.file_label"])
        self.assertIn("1080p", window.properties["silo.file_label"])
        self.assertTrue(window.hint(103).startswith("Version: 1080p"))
        self.assertEqual(window.properties["silo.badge.0"], "FHD")
        self.app.play.return_value = "file-b"
        window.onClick(101)
        self.app.play.assert_called_once_with(refreshed, resume=True, file_id="file-b", subtitle_index=None)
        self.assertEqual(window.selected_file_id, "file-b")
        self.assertTrue(window.file_confirmed)

    def test_file_picker_cancel_leaves_selection_untouched(self):
        window = self.window(movie_item(multiple=True))
        window.selected_file_id = "file-a"
        self.app.choose_file.return_value = None
        window.onClick(103)
        self.assertEqual(window.selected_file_id, "file-a")
        self.app.refresh_item.assert_not_called()

    def test_play_start_and_resume_controls_keep_distinct_intents(self):
        window = self.window(movie_item())
        self.app.play.return_value = None
        for control_id, intent in ((100, None), (101, True), (104, False)):
            window.onClick(control_id)
            self.assertIs(self.app.play.call_args.kwargs["resume"], intent)

    def test_primary_focus_is_generic_play_even_when_resume_exists(self):
        window = self.window(movie_item())
        self.app.options.return_value["resume_behavior"] = "start"
        window.onInit()
        self.assertEqual(window.focus, 100)
        self.assertEqual(window.properties["silo.resume"], "true")
        # Play starts over with this setting, so Resume gets its own circle.
        self.assertEqual(window.properties["silo.play_label"], "Play")
        self.assertEqual(window.properties["silo.resume_button"], "true")
        self.assertEqual(window.visible_buttons, [100, 101, 104] + MARKS)

    def test_resume_preference_puts_the_position_on_play_and_lays_out_the_row(self):
        window = self.window(movie_item(4000, multiple=True))
        window.onInit()
        self.assertEqual(window.properties["silo.play_label"], "Resume 1:06:40")
        self.assertEqual(window.properties["silo.resume_button"], "")
        self.assertEqual(window.visible_buttons, [100, 104, 103] + MARKS)
        play_width = window.getControl(100).setWidth.call_args.args[0]
        window.getControl(1400).setPosition.assert_called_with(100, 556)
        window.getControl(1404).setPosition.assert_called_with(100 + play_width + 18, 556)
        window.getControl(1403).setPosition.assert_called_with(100 + play_width + 18 + 76 + 18, 556)
        window.onFocus(104)
        self.assertEqual(window.properties["silo.hint"], "Start over")
        window.onFocus(100)
        self.assertEqual(window.properties["silo.hint"], "")

    def test_preroll_button_shows_on_movies_only_with_a_nexroll_server(self):
        window = self.window(movie_item(0))
        window.onInit()
        self.assertNotIn(111, window.visible_buttons)
        self.assertEqual(window.properties["silo.prerolls_button"], "")
        self.app.options.return_value.update(nexroll_url="http://nexroll.lan:9393")
        window.update_actions()
        self.assertEqual(window.visible_buttons, [100, 111] + MARKS)
        self.assertEqual(window.properties["silo.prerolls_button"], "true")
        series = self.series_window()
        self.assertNotIn(111, series.visible_buttons)

    def test_preroll_button_plays_from_the_start_the_other_way_round_from_the_setting(self):
        self.app.options.return_value.update(nexroll_url="http://nexroll.lan:9393", prerolls=False)
        self.app.play.return_value = None
        window = self.window(movie_item(0))
        window.onInit()
        window.onFocus(111)
        self.assertEqual(window.properties["silo.hint"], "Play with prerolls")
        self.assertEqual(window.properties["silo.prerolls_on"], "")
        window.onClick(111)
        self.app.play.assert_called_once_with(window.item, resume=False, file_id="file-a", subtitle_index=None,
                                              with_prerolls=True)
        self.app.options.return_value.update(prerolls=True)
        window = self.window(movie_item(4000))
        window.onInit()
        self.assertEqual(window.visible_buttons, [100, 111, 104] + MARKS)
        self.assertEqual(window.properties["silo.prerolls_on"], "true")
        window.onFocus(111)
        self.assertEqual(window.properties["silo.hint"], "Start over without prerolls")
        window.onClick(111)
        self.assertIs(self.app.play.call_args.kwargs["with_prerolls"], False)
        self.assertIs(self.app.play.call_args.kwargs["resume"], False)

    def subtitled_item(self, multiple=True):
        item = movie_item(multiple=multiple)
        item["versions"][0]["subtitle_tracks"] = [
            {"index": 3, "language": "eng", "title": "Full", "external": False},
            {"index": 4, "language": "fre", "forced": True, "external": False},
            {"index": 5, "language": "eng", "external": True, "file_name": "Example.en.srt"},
        ]
        return item

    def test_play_uses_the_displayed_version_without_asking_again(self):
        window = self.window(movie_item(multiple=True))
        window.onInit()
        self.assertEqual(window.selected_file_id, "file-a")
        self.app.play.return_value = "file-a"
        window.onClick(100)
        self.assertEqual(self.app.play.call_args.kwargs["file_id"], "file-a")
        self.app.choose_file.assert_not_called()

    def test_subtitle_starts_from_preferences_and_a_pick_is_remembered(self):
        self.app.subtitle_default.return_value = (1, "auto")
        window = self.window(self.subtitled_item())
        window.onInit()
        self.assertTrue(window.properties["silo.subtitle_label"].endswith("(Auto)"))
        self.app.choose_subtitle.side_effect = lambda choices, current: None  # Off
        window.onClick(106)
        self.assertEqual(window.properties["silo.subtitle_label"], "Subtitles: Off")
        self.assertIsNone(self.app.remember_subtitle.call_args.args[2])
        self.app.play.return_value = "file-a"
        window.onClick(100)
        self.assertIsNone(self.app.play.call_args.kwargs["subtitle_index"])

    def test_subtitle_button_lists_tracks_and_play_sends_the_choice(self):
        window = self.window(self.subtitled_item())
        window.onInit()
        self.assertEqual(window.properties["silo.has_subtitles"], "true")
        self.assertEqual(window.properties["silo.subtitle_label"], "Subtitles: Off")
        self.assertIn(106, window.visible_buttons)
        offered = None

        def choose(choices, current):
            nonlocal offered
            offered = choices
            return 1  # first embedded track, after the one external file

        self.app.choose_subtitle.side_effect = choose
        window.onFocus(106)
        window.onClick(106)
        self.assertEqual([index for index, _ in offered], [0, 1, 2])
        self.assertIn("External file", offered[0][1])
        self.assertEqual(window.subtitle_index, 1)
        self.assertEqual(window.properties["silo.subtitle_label"], "Subtitles: ENG · Full")
        self.assertEqual(window.properties["silo.hint"], "Subtitles: ENG · Full")
        self.app.play.return_value = "file-a"
        window.onClick(100)
        self.assertEqual(self.app.play.call_args.kwargs["subtitle_index"], 1)

    def test_subtitle_cancel_keeps_choice_and_new_version_resets_it(self):
        item = self.subtitled_item()
        window = self.window(item)
        window.onInit()
        self.app.choose_subtitle.return_value = 2
        window.onClick(106)
        self.app.choose_subtitle.return_value = False
        window.onClick(106)
        self.assertEqual(window.subtitle_index, 2)
        self.app.choose_file.return_value = "file-b"
        self.app.refresh_item.return_value = item
        window.onClick(103)
        self.assertIsNone(window.subtitle_index)
        self.assertEqual(window.properties["silo.has_subtitles"], "")
        self.assertNotIn(106, window.visible_buttons)

    def test_completed_progress_hides_resume_and_spoiler_setting_keeps_credit(self):
        item = movie_item()
        item.update(overview="A spoiler", cast=[{"name": "Actor"}], rating_imdb=8.5)
        item["user_data"]["played"] = True
        window = self.window(item)
        self.app.options.return_value["show_plot"] = False
        window.onInit()
        self.assertEqual(window.properties["silo.resume"], "")
        self.assertEqual(window.properties["silo.play_label"], "Play")
        self.assertEqual(window.visible_buttons, [100] + MARKS)
        self.assertEqual(window.properties["silo.plot"], "")
        self.assertEqual(window.properties["silo.credit"], "Starring Actor")
        self.assertIn("IMDb 8.5", window.properties["silo.meta"])

    def test_series_play_button_plays_next_up_and_names_the_episode(self):
        window = self.series_window()
        self.assertEqual(window.visible_buttons, [105] + MARKS)
        self.assertEqual(window.properties["silo.playable"], "")
        self.assertEqual(window.properties["silo.continue_label"], "Play S1:E2")
        self.assertEqual(window.focus, 105)
        self.app.play_next.return_value = "file-x"
        window.onClick(105)
        self.app.play_next.assert_called_once_with(window.item)
        self.app.play.assert_not_called()
        self.app.open_item.assert_not_called()

    def test_series_progress_reads_resume_and_series_without_next_up_has_no_play(self):
        window = self.series_window(user_data={"position_seconds": 300, "is_in_progress": True})
        self.assertEqual(window.properties["silo.continue_label"], "Resume S1:E2")
        window = self.window(series_item(play_content_id=None), SEASONS)
        window.onInit()
        self.assertEqual(window.visible_buttons, MARKS)
        self.assertEqual(window.focus, 107)

    # ---------------------------------------------------- seasons/episodes
    def test_seasons_are_ordered_with_specials_last_and_open_on_next_up_season(self):
        window = self.series_window()
        labels = [entry.label for entry in window.getControl(510).addItems.call_args.args[0]]
        self.assertEqual(labels, ["Season 1", "Season 2", "Specials"])
        self.assertEqual(window.season_index, 0)
        window.getControl(510).selectItem.assert_called_with(0)
        self.assertEqual(window.properties["silo.has_seasons"], "true")
        window = self.series_window(play_season_number=2)
        window.getControl(510).selectItem.assert_called_with(1)
        self.assertEqual(self.app.episodes.call_args.args[0]["content_id"], "season:2")

    def test_episode_rail_captions_and_next_up_selection(self):
        window = self.series_window()
        entries = window.getControl(520).addItems.call_args.args[0]
        self.assertEqual(entries[1].label, "S01E02 · Chapter 2")
        self.assertEqual(entries[1].label2, "2024-01-02 · 42 min")
        window.getControl(520).selectItem.assert_called_with(1)
        self.assertEqual(window.properties["silo.has_episodes"], "true")

    def test_episodes_load_once_per_season(self):
        window = self.series_window()
        rail = window.getControl(520)
        for position in (1, 0, 1):
            window.getControl(510).getSelectedPosition.return_value = position
            window.season_settled()
        self.assertEqual([call.args[0]["content_id"] for call in self.app.episodes.call_args_list],
                         ["season:1", "season:2"])
        self.assertEqual(rail.addItems.call_args.args[0][0].label, "S02E01 · Chapter 1")

    def test_season_moves_wait_for_focus_to_settle_and_click_applies_now(self):
        window = self.series_window()
        window.season_settle = MagicMock()
        window.onFocus(510)
        window.onAction(Action(RIGHT))
        window.season_settle.trigger.assert_called_once_with()
        self.assertEqual(self.app.episodes.call_count, 1)
        window.getControl(510).getSelectedPosition.return_value = 2
        window.onClick(510)
        window.season_settle.cancel.assert_called_once_with()
        self.assertEqual(self.app.episodes.call_args.args[0]["content_id"], "season:0")

    def test_failed_season_load_is_not_cached(self):
        window = self.series_window()
        self.app.guard.side_effect = lambda callback: None
        window.getControl(510).getSelectedPosition.return_value = 1
        window.season_settled()
        self.assertEqual(window.episodes, [])
        self.assertEqual(window.properties["silo.has_episodes"], "")
        self.assertNotIn("season:2", window.episode_cache)

    def test_focusing_an_episode_swaps_the_hero_and_leaving_restores_it(self):
        window = self.series_window()
        self.assertEqual(window.properties["silo.title"], "EXAMPLE SHOW")
        self.assertEqual(window.properties["silo.logo"], "https://img.example/series:1/logo")
        window.getControl(520).getSelectedPosition.return_value = 2
        window.onFocus(520)
        self.assertEqual(window.properties["silo.supertitle"], "Example Show")
        self.assertEqual(window.properties["silo.title"], "CHAPTER 3")
        self.assertEqual(window.properties["silo.logo"], "")
        self.assertEqual(window.properties["silo.plot"], "Episode 3")
        self.assertIn("S1 · E3", window.properties["silo.meta"])
        self.assertEqual(window.properties["silo.rating"], "TV-14")
        self.assertEqual(window.properties["silo.backdrop"], "https://img.example/series:1/backdrop")
        window.getControl(520).getSelectedPosition.return_value = 0
        window.onAction(Action(LEFT))
        self.assertEqual(window.properties["silo.title"], "CHAPTER 1")
        window.onFocus(105)
        self.assertEqual(window.properties["silo.title"], "EXAMPLE SHOW")
        self.assertEqual(window.properties["silo.supertitle"], "")
        self.assertEqual(window.properties["silo.plot"], "A show.")

    def test_season_page_lists_its_episodes_without_capsules(self):
        season = {"content_id": "season:1", "type": "season", "season_number": 1, "title": "Season 1",
                  "play_content_id": "episode:1-3"}
        window = self.window(season, episodes_for({"season_number": 1}))
        window.onInit()
        self.assertEqual(window.properties["silo.has_seasons"], "")
        self.assertEqual(window.properties["silo.has_episodes"], "true")
        self.assertEqual(window.properties["silo.continue_label"], "Play E3")
        self.app.episodes.assert_not_called()

    def test_episode_page_shows_series_title_above_episode_title(self):
        episode = dict(episodes_for({"season_number": 1})[0], series_title="Example Show",
                       versions=movie_item()["versions"], title="Pilot: Part One")
        window = self.window(episode)
        window.onInit()
        self.assertEqual(window.properties["silo.supertitle"], "Example Show")
        self.assertEqual(window.properties["silo.title"], "PILOT")
        self.assertEqual(window.properties["silo.title2"], "PART ONE")
        self.assertEqual(window.properties["silo.logo"], "")
        window.getControl(1103).setPosition.assert_called_with(100, 226)
        window.getControl(1102).setPosition.assert_called_with(100, 146)
        window.getControl(1101).setPosition.assert_called_with(100, 106)

    # ------------------------------------------------- zones and sections
    def test_up_and_down_move_between_zones_and_skip_hidden_ones(self):
        self.app.similar.return_value = [{"content_id": "movie:9", "type": "movie", "title": "Other"}]
        window = self.series_window(cast=[{"name": "Actor One"}])
        self.assertEqual(window.available_zones(), ["buttons", "seasons", "episodes", "cast", "similar"])
        steps = []
        for _ in range(5):
            window.onAction(Action(DOWN))
            steps.append((window.focus, window.scroll_offset))
        self.assertEqual(steps, [(510, 0), (520, 0), (530, 960), (540, 1360), (540, 1360)])
        window.getControl(1000).setPosition.assert_called_with(0, -1360)
        window.onAction(Action(UP))
        self.assertEqual((window.focus, window.scroll_offset), (530, 960))

        movie = movie_item()
        movie["cast"] = [{"name": "Actor One"}]
        self.app.similar.return_value = []
        window = self.window(movie)
        window.onInit()
        window.onFocus(104)
        self.assertEqual(window.available_zones(), ["buttons", "cast"])
        window.onAction(Action(DOWN))
        self.assertEqual((window.focus, window.scroll_offset), (530, 700 - 140))
        window.onAction(Action(DOWN))
        self.assertEqual(window.focus, 530)
        window.onAction(Action(UP))
        # Up returns to the button that was focused last, and the page scrolls back.
        self.assertEqual((window.focus, window.scroll_offset), (104, 0))

    def test_audio_button_picks_a_track_saves_it_and_plays_with_it(self):
        item = movie_item(position=0)
        item["versions"][0]["audio_tracks"] = [{"language": "eng", "codec": "ac3", "channels": 6},
                                               {"language": "jpn", "codec": "aac", "channels": 2}]
        self.app.audio_default.return_value = (0, "en")
        window = self.window(item)
        window.onInit()
        self.assertIn(ui_details.AUDIO, window.focusable_buttons)
        self.assertEqual(window.properties["silo.has_audio_choice"], "true")
        self.assertEqual(window.hint(ui_details.AUDIO), "Audio: English · AC3 · 5.1 (Auto)")
        # Untouched, Play leaves audio to the usual preferences.
        self.app.play.return_value = None
        window.onClick(ui_details.PLAY)
        self.assertNotIn("audio_index", self.app.play.call_args.kwargs)
        self.app.dialog.select.return_value = 1
        window.onClick(ui_details.AUDIO)
        self.assertEqual(self.app.dialog.select.call_args.args, (
            "Audio", ["English · AC3 · 5.1", "Japanese · AAC · Stereo", "Reset to automatic"]))
        self.assertEqual(self.app.dialog.select.call_args.kwargs, {"preselect": 0})
        self.assertEqual(self.app.remember_audio.call_args.args[2], 1)
        self.assertEqual(window.hint(ui_details.AUDIO), "Audio: Japanese · AAC · Stereo")
        window.onClick(ui_details.PLAY)
        self.assertEqual(self.app.play.call_args.kwargs["audio_index"], 1)

        single = movie_item(position=0)
        single["versions"][0]["audio_tracks"] = [{"language": "eng", "codec": "ac3", "channels": 6}]
        window = self.window(single)
        window.onInit()
        self.assertNotIn(ui_details.AUDIO, window.focusable_buttons)
        self.assertEqual(window.properties["silo.has_audio_choice"], "")

    def test_audio_change_updates_auto_subtitles_and_reset_reads_the_server_default(self):
        item = self.subtitled_item(multiple=False)
        item["versions"][0]["audio_tracks"] = [{"language": "jpn"}, {"language": "eng"}]
        self.app.audio_default.return_value = (0, "ja")
        self.app.subtitle_default.side_effect = [(1, "auto"), (None, "auto"), (1, "auto")]
        self.app.refresh_item.return_value = item
        window = self.window(item)
        window.onInit()
        self.app.dialog.select.return_value = 1
        window.onClick(ui_details.AUDIO)
        self.assertEqual(self.app.subtitle_default.call_args.kwargs["audio_index"], 1)
        self.assertIsNone(window.subtitle_index)
        self.app.dialog.select.return_value = 2
        window.onClick(ui_details.AUDIO)
        self.app.reset_audio.assert_called_once_with(item)
        self.app.refresh_item.assert_called_once_with(item, "file-a")
        self.assertEqual((window.audio_source, window.audio_index, window.subtitle_index), ("auto", 0, 1))

    def test_audio_change_preserves_an_explicit_subtitle_pick(self):
        item = self.subtitled_item(multiple=False)
        item["versions"][0]["audio_tracks"] = [{"language": "jpn"}, {"language": "eng"}]
        self.app.subtitle_default.return_value = (None, "auto")
        window = self.window(item)
        window.onInit()
        self.app.choose_subtitle.return_value = 1
        window.onClick(ui_details.SUBTITLES)
        self.app.dialog.select.return_value = 1
        window.onClick(ui_details.AUDIO)
        self.assertEqual((window.subtitle_index, window.subtitle_source), (1, "picked"))

    def test_long_synopsis_offers_read_more_above_the_buttons(self):
        movie = movie_item()
        movie["overview"] = "A long story that keeps going. " * 12
        window = self.window(movie)
        window.onInit()
        self.assertEqual(window.properties["silo.plot_more"], "true")
        self.assertEqual(window.available_zones(), ["synopsis", "buttons"])
        self.assertEqual(window.focus, ui_details.PLAY)  # Opening still focuses Play.
        window.onAction(Action(UP))
        self.assertEqual(window.focus, ui_details.READ_MORE)
        window.onClick(ui_details.READ_MORE)
        self.assertEqual(self.app.dialog.textviewer.call_args.args, ("Example", movie["overview"].strip()))
        window.onAction(Action(DOWN))
        self.assertEqual(window.focus, ui_details.PLAY)

        short = movie_item()
        short["overview"] = "A short story."
        window = self.window(short)
        window.onInit()
        self.assertEqual(window.properties["silo.plot_more"], "")
        self.assertEqual(window.available_zones(), ["buttons"])
        window.onAction(Action(UP))
        self.assertEqual(window.focus, ui_details.PLAY)

    def test_similar_failures_leave_the_section_hidden(self):
        for failure in (ValueError("offline"), None):
            if failure:
                self.app.similar.side_effect = failure
            else:
                self.app.similar.side_effect = None
                self.app.similar.return_value = []
            window = self.window(movie_item())
            window.onInit()
            self.assertEqual(window.properties["silo.has_similar"], "")
            self.assertNotIn("similar", window.available_zones())

    def test_similar_titles_open_their_details(self):
        related = [{"content_id": "movie:9", "type": "movie", "title": "Other", "year": 2020},
                   {"content_id": "person:1", "type": "person"}]
        self.app.similar.return_value = related
        window = self.window(movie_item())
        window.onInit()
        self.assertEqual(window.properties["silo.has_similar"], "true")
        entries = window.getControl(540).addItems.call_args.args[0]
        self.assertEqual([entry.label for entry in entries], ["Other"])
        window.onClick(540)
        self.app.open_item.assert_called_once_with(related[0])

    def test_cast_photos_resolve_and_fall_back_to_initials(self):
        item = movie_item()
        item["cast"] = [{"name": "Actor One", "character": "Hero", "photo_url": "https://cdn.example/a.jpg"},
                        {"name": "Actor Two", "photo_url": "people/b.jpg"},
                        {"name": "Actor Three"}, {"character": "Nameless"}]
        window = self.window(item)
        window.onInit()
        entries = window.getControl(530).addItems.call_args.args[0]
        self.assertEqual([entry.label for entry in entries], ["Actor One", "Actor Two", "Actor Three"])
        self.assertEqual(entries[0].label2, "Hero")
        self.assertEqual(entries[0].art, {"thumb": "https://cdn.example/a.jpg"})
        self.assertEqual(entries[1].art, {"thumb": "https://img.example/people/b.jpg/poster"})
        self.assertEqual(entries[2].art, {})
        self.assertEqual(entries[2].properties["silo.initials"], "AT")
        self.assertEqual(window.properties["silo.has_cast"], "true")

    def test_meta_row_places_chip_badges_then_facts(self):
        item = movie_item()
        item.update(content_rating="PG-13", year=2021, runtime=125)
        window = self.window(item)
        window.onInit()
        self.assertEqual(window.properties["silo.rating"], "PG-13")
        self.assertEqual(window.properties["silo.badge.0"], "4K")
        self.assertEqual(window.properties["silo.badge.1"], "HDR")
        self.assertEqual(window.properties["silo.badge.2"], "")
        self.assertEqual(window.properties["silo.meta"], "2021 · 2h 5m")
        window.getControl(1201).setPosition.assert_called_with(100, 294)
        meta_x = window.getControl(1230).setPosition.call_args.args[0]
        self.assertGreater(meta_x, window.getControl(1212).setPosition.call_args.args[0])

    # ------------------------------------------------ personal marks & More
    def route(self, responses):
        """Answer client.request by (method, path); record every call."""
        calls = []

        def request(method, path, body=None, params=None):
            calls.append((method, path, body))
            return responses.get((method, path))

        self.app.client.request.side_effect = request
        return calls

    def choose_more(self, window, label):
        def contextmenu(labels):
            self.menu = labels
            return labels.index(label) if label in labels else -1

        self.app.dialog.contextmenu.side_effect = contextmenu
        window.onClick(109)

    def test_watchlist_and_favorite_toggle_through_the_personal_routes(self):
        calls = self.route({})
        item = movie_item()
        item["user_state"] = {"in_watchlist": False, "is_favorite": True, "played": False}
        window = self.window(item)
        window.onInit()
        self.assertEqual(window.properties["silo.marks"], "true")
        self.assertEqual(window.properties["silo.in_watchlist"], "")
        self.assertEqual(window.properties["silo.favorite"], "true")
        window.onFocus(107)
        self.assertEqual(window.properties["silo.hint"], "Add to watchlist")
        window.onClick(107)
        self.assertEqual(calls[-1], ("PUT", "/watchlist/movie%3A1", None))
        self.assertEqual(window.properties["silo.in_watchlist"], "true")
        self.assertEqual(window.properties["silo.hint"], "Remove from watchlist")
        window.onClick(107)
        self.assertEqual(calls[-1], ("DELETE", "/watchlist/movie%3A1", None))
        self.assertEqual(window.properties["silo.in_watchlist"], "")
        window.onClick(108)
        self.assertEqual(calls[-1], ("DELETE", "/favorites/movie%3A1", None))
        self.assertEqual(window.properties["silo.favorite"], "")
        self.assertEqual(window.properties["silo.hint"], "Add to favorites")

    def test_round_buttons_follow_the_row_and_take_focus_without_play(self):
        window = self.window(movie_item(0))
        window.onInit()
        self.assertEqual(window.visible_buttons, [100] + MARKS)
        play_width = window.getControl(100).setWidth.call_args.args[0]
        window.getControl(1407).setPosition.assert_called_with(100 + play_width + 18, 556)
        window.getControl(1409).setPosition.assert_called_with(100 + play_width + 18 + 2 * (76 + 18), 556)
        window.onFocus(109)
        self.assertEqual(window.properties["silo.hint"], "More")

    def test_more_menu_on_a_movie_marks_watched_and_shows_media_info(self):
        calls = self.route({})
        item = self.subtitled_item(multiple=False)
        item["versions"][0].update(container="mkv", file_size=4 * 1024 ** 3, bitrate=12000, duration=7200,
                                   video_tracks=[{"codec": "hevc", "width": 3840, "height": 2160,
                                                  "video_range_type": "HDR10", "bit_depth": 10}],
                                   audio_tracks=[{"language": "eng", "codec": "truehd", "channels": 8,
                                                  "default": True}])
        window = self.window(item)
        window.onInit()
        self.choose_more(window, "Media info")
        self.assertEqual(self.menu, ["Mark as watched", "Rate", "Media info"])
        title, text = self.app.dialog.textviewer.call_args.args
        self.assertEqual(title, "Media info")
        for expected in ("Example.UHD.mkv", "MKV · 2160p · 4.00 GB · 12000 kbps · 2:00:00",
                         "HEVC · 3840x2160 · HDR10 · 10-bit", "English · TRUEHD · 7.1 · Default",
                         "English · Full", "French · Forced", "External"):
            self.assertIn(expected, text)
        refreshed = dict(item, user_data={"played": True})
        self.app.refresh_item.return_value = refreshed
        self.choose_more(window, "Mark as watched")
        self.assertIn(("POST", "/watched/movie%3A1", None), calls)
        self.app.refresh_item.assert_called_with(item, "file-a")
        self.assertIs(window.item, refreshed)
        self.choose_more(window, "Mark as unwatched")
        self.assertEqual(calls[-1], ("DELETE", "/watched/movie%3A1", None))

    def test_more_menu_on_a_series_shuffles_and_marks_the_selected_season(self):
        calls = self.route({("GET", "/shuffles/capabilities"): {"state": "available",
                                                                 "scope_kinds": ["series", "season"]}})
        window = self.series_window()
        with patch.object(ui_details.svc_shuffle, "play_shuffle", return_value=0) as play_shuffle:
            self.choose_more(window, "Shuffle series")
            play_shuffle.assert_called_once_with(self.app, series_id="series:1")
            self.assertEqual(self.menu[:4], ["Shuffle series", "Shuffle Season 1", "Mark as watched",
                                             "Mark Season 1 as watched"])
            self.choose_more(window, "Shuffle Season 1")
            play_shuffle.assert_called_with(self.app, season_id="season:1")
        self.assertEqual([call for call in calls if call[1] == "/shuffles/capabilities"],
                         [("GET", "/shuffles/capabilities", None)])
        self.app.refresh_item.return_value = window.item
        fetched = self.app.episodes.call_count
        self.choose_more(window, "Mark Season 1 as watched")
        self.assertEqual(calls[-1], ("POST", "/watched/season%3A1", None))
        self.assertEqual(self.app.episodes.call_count, fetched + 1)
        self.assertTrue(window.seasons[0]["user_data"]["played"])
        self.choose_more(window, "Mark Season 1 as unwatched")
        self.assertEqual(calls[-1], ("DELETE", "/watched/season%3A1", None))

    def test_rating_a_movie_saves_stars_and_shows_them_in_the_menu(self):
        calls = self.route({})
        window = self.window(movie_item())
        window.onInit()
        self.app.dialog.select.return_value = 1  # 5, 4, 3, 2, 1 stars
        self.choose_more(window, "Rate")
        heading, labels = self.app.dialog.select.call_args.args
        self.assertEqual(labels, ["5 stars", "4 stars", "3 stars", "2 stars", "1 star"])
        self.assertEqual(self.app.dialog.select.call_args.kwargs["preselect"], -1)
        # Silo stores a rating as 1 to 10, two per star.
        self.assertEqual(calls[-1], ("PUT", "/ratings/movie%3A1", {"rating": 8}))
        self.assertEqual(window.item["user_rating"], 8)
        self.choose_more(window, "nothing")
        self.assertIn("Rate (4 stars)", self.menu)

    def test_changing_or_removing_a_rating(self):
        calls = self.route({})
        window = self.window(dict(movie_item(), user_rating=8))
        window.onInit()
        self.app.dialog.select.return_value = 5  # Remove rating, offered once rated
        self.choose_more(window, "Rate (4 stars)")
        labels = self.app.dialog.select.call_args.args[1]
        self.assertEqual(labels[-1], "Remove rating")
        self.assertEqual(self.app.dialog.select.call_args.kwargs["preselect"], 1)
        self.assertEqual(calls[-1], ("DELETE", "/ratings/movie%3A1", None))
        self.assertIsNone(window.item["user_rating"])
        self.choose_more(window, "nothing")
        self.assertIn("Rate", self.menu)

    def test_choosing_the_same_rating_or_cancelling_sends_nothing(self):
        calls = self.route({})
        window = self.window(dict(movie_item(), user_rating=6))
        window.onInit()
        for chosen in (2, -1):  # 3 stars again, then Back
            self.app.dialog.select.return_value = chosen
            self.choose_more(window, "Rate (3 stars)")
        self.assertFalse([call for call in calls if call[1].startswith("/ratings/")])

    def test_a_half_star_rating_from_another_app_shows_and_can_be_changed(self):
        calls = self.route({})
        window = self.window(dict(movie_item(), user_rating=7))
        window.onInit()
        self.app.dialog.select.return_value = 0  # 5 stars
        self.choose_more(window, "Rate (3.5 stars)")
        self.assertEqual(self.app.dialog.select.call_args.kwargs["preselect"], -1)
        self.assertEqual(calls[-1], ("PUT", "/ratings/movie%3A1", {"rating": 10}))
        self.assertEqual(ui_details.stars_label(1), "0.5 stars")
        self.assertEqual(ui_details.stars_label(2), "1 star")

    def test_series_can_be_rated_but_episodes_and_seasons_cannot(self):
        self.route({("GET", "/shuffles/capabilities"): {"state": "available", "scope_kinds": []}})
        window = self.series_window()
        self.choose_more(window, "nothing")
        self.assertIn("Rate", self.menu)
        for kind in ("episode", "season"):
            window.item = dict(window.item, type=kind)
            self.choose_more(window, "nothing")
            self.assertNotIn("Rate", self.menu, kind)

    def test_shuffle_is_hidden_when_the_server_cannot_shuffle(self):
        self.route({("GET", "/shuffles/capabilities"): {"state": "not_configured", "scope_kinds": []}})
        window = self.series_window()
        self.choose_more(window, "nothing")
        self.assertFalse(any(label.startswith("Shuffle") for label in self.menu))

    def test_season_page_shuffles_the_season_and_reloads_its_episodes_after_marking(self):
        calls = self.route({("GET", "/shuffles/capabilities"): {"state": "available", "scope_kinds": ["season"]}})
        season = {"content_id": "season:1", "type": "season", "season_number": 1, "series_id": "series:1",
                  "title": "Season 1"}
        window = self.window(season, episodes_for({"season_number": 1}))
        window.onInit()
        with patch.object(ui_details.svc_shuffle, "play_shuffle", return_value=0) as play_shuffle:
            self.choose_more(window, "Shuffle season")
        play_shuffle.assert_called_once_with(self.app, season_id="season:1")
        self.assertIn("Go to series", self.menu)
        self.assertNotIn("Go to season 1", self.menu)
        self.app.refresh_item.return_value = season
        self.choose_more(window, "Mark as watched")
        self.assertEqual(calls[-1], ("POST", "/watched/season%3A1", None))
        self.app.episodes.assert_called_once_with(season)

    def test_episode_more_menu_goes_to_its_season_and_series(self):
        self.app.client.seasons.return_value = {"items": SEASONS}
        episode = dict(episodes_for({"season_number": 2})[0], series_id="series:1", versions=movie_item()["versions"])
        window = self.window(episode)
        window.onInit()
        self.choose_more(window, "Go to season 2")
        self.app.client.seasons.assert_called_once_with("series:1")
        self.assertEqual(self.app.open_item.call_args.args[0]["content_id"], "season:2")
        self.choose_more(window, "Go to series")
        self.app.open_item.assert_called_with({"content_id": "series:1"})

    def test_translate_description_needs_the_capability_and_a_pending_language(self):
        item = dict(movie_item(), pending_translation_language="de")
        path = "/catalog/items/movie%3A1/translate-description"
        calls = self.route({("GET", "/capabilities/metadata-ai"): {"state": "available", "on_view": "button"}})
        self.app.refresh_item.return_value = item
        window = self.window(item)
        window.onInit()
        self.choose_more(window, "Translate description")
        self.assertIn(("POST", path, {"target_language": "de"}), calls)
        self.app.dialog.notification.assert_called_once()
        for capability, pending in (({"state": "not_configured", "on_view": "off"}, "de"),
                                    ({"state": "available", "on_view": "off"}, "de"),
                                    ({"state": "available", "on_view": "auto"}, None)):
            self.route({("GET", "/capabilities/metadata-ai"): capability})
            window = self.window(dict(movie_item(), pending_translation_language=pending))
            window.onInit()
            self.choose_more(window, "nothing")
            self.assertNotIn("Translate description", self.menu)

    def test_cancelling_the_more_menu_does_nothing(self):
        calls = self.route({})
        window = self.window(movie_item())
        window.onInit()
        self.choose_more(window, "nothing")
        self.assertEqual([call for call in calls if call[0] != "GET"], [])

    # ------------------------------------------------------- cast & extras
    def test_cast_cards_open_the_person_screen(self):
        item = movie_item()
        item["cast"] = [{"name": "Actor One", "character": "Hero", "person_id": "person-7"}, {"name": "Actor Two"}]
        window = self.window(item)
        window.onInit()
        window.onClick(530)
        self.app.open_screen.assert_called_once_with("person", person_id="person-7", name="Actor One")
        window.getControl(530).getSelectedPosition.return_value = 1
        window.onClick(530)
        self.assertEqual(self.app.open_screen.call_count, 1)

    def trailer_item(self):
        item = movie_item()
        item["extras"] = [{"content_id": "extra:9", "kind": "behind_the_scenes", "duration_seconds": 125,
                           "file_id": 9}]
        item["videos"] = [{"kind": "trailer", "site": "YouTube", "site_key": "abcDEF12345", "name": "Official Trailer"},
                          {"kind": "teaser", "site": "vimeo", "site_key": "123456"},
                          {"kind": "clip", "site": "youtube", "site_key": "bad key&x=1"}]
        return item

    def test_youtube_trailers_show_only_with_the_youtube_addon(self):
        window = self.window(self.trailer_item())
        window.onInit()
        self.xbmc.getCondVisibility.assert_called_with("System.HasAddon(plugin.video.youtube)")
        entries = window.getControl(560).addItems.call_args.args[0]
        self.assertEqual([(entry.label, entry.label2) for entry in entries],
                         [("Behind the Scenes", "Behind the Scenes · 2:05")])
        self.assertEqual(window.properties["silo.has_extras"], "true")
        self.xbmc.getCondVisibility.return_value = True
        window = self.window(self.trailer_item())
        window.onInit()
        entries = window.getControl(560).addItems.call_args.args[0]
        self.assertEqual([entry.label for entry in entries], ["Behind the Scenes", "Official Trailer"])
        self.assertEqual(entries[1].art, {"thumb": "https://i.ytimg.com/vi/abcDEF12345/hqdefault.jpg"})
        window.getControl(560).getSelectedPosition.return_value = 1
        window.onClick(560)
        self.xbmc.Player.return_value.play.assert_called_once_with(
            "plugin://plugin.video.youtube/play/?video_id=abcDEF12345")
        self.app.play.assert_not_called()

    def test_no_trailers_hides_the_row(self):
        window = self.window(movie_item())
        window.onInit()
        self.assertEqual(window.properties["silo.has_extras"], "")
        self.assertNotIn("extras", window.available_zones())

    def test_local_extras_play_as_catalog_items(self):
        extra = {"content_id": "extra:9", "type": "extra", "title": "Making Of", "versions": movie_item()["versions"]}
        self.app.client.item.return_value = extra
        window = self.window(self.trailer_item())
        window.onInit()
        window.onClick(560)
        self.app.client.item.assert_called_once_with("extra:9")
        played = self.app.play.call_args.args[0]
        self.assertEqual(played["content_id"], "extra:9")
        self.assertEqual(played["type"], "movie")
        self.assertEqual(played["versions"], extra["versions"])
        self.xbmc.Player.return_value.play.assert_not_called()

    # -------------------------------------------------------------- facts
    def test_details_table_lists_facts_in_the_android_order(self):
        item = movie_item()
        item.update(title="Example", original_title="Exemple", original_language="fr", studios=["Example Studio"],
                    networks=["Example Network"], countries=["France", "Canada"], genres=["Drama", "Comedy"],
                    release_date="2021-03-09", crew=[{"name": "Example Director", "job": "Director"},
                                                     {"name": "Example Writer", "job": "Screenplay"}],
                    ratings=[{"source": "imdb", "name": "IMDb", "display": "8.1"},
                             {"source": "rt_critic", "name": "Rotten Tomatoes", "display": "91%"}])
        item["versions"][0]["audio_tracks"] = [{"language": "fre"}, {"language": "eng"}, {"language": "fra"}]
        window = self.window(item)
        window.onInit()
        rows = [(entry.label, entry.label2) for entry in window.getControl(570).addItems.call_args.args[0]]
        self.assertEqual(rows, [("DIRECTOR", "Example Director"), ("WRITTEN BY", "Example Writer"),
                                ("STUDIO", "Example Studio"), ("NETWORK", "Example Network"),
                                ("COUNTRY", "France, Canada"), ("ORIGINAL TITLE", "Exemple"),
                                ("ORIGINAL LANGUAGE", "French"), ("AUDIO", "French, English"),
                                ("GENRES", "Drama, Comedy"), ("RELEASED", "March 9, 2021"),
                                ("RATINGS", "IMDb 8.1 · Rotten Tomatoes 91%")])
        self.assertEqual(window.properties["silo.has_facts"], "true")
        self.assertEqual(window.available_zones(), ["buttons", "facts"])
        window.onAction(Action(DOWN))
        self.assertEqual((window.focus, window.scroll_offset), (570, 700 - 140))
        window.getControl(6000).setPosition.assert_called_with(0, 700)

    def test_series_and_episode_dates_and_rating_fallbacks(self):
        series = series_item(first_air_date="2019-01-02", last_air_date="2023-12-31", rating_tmdb=7.25)
        self.assertEqual(ui_details.facts(series), [("First aired", "January 2, 2019"),
                                                    ("Last aired", "December 31, 2023"), ("Ratings", "TMDB 7.2")])
        episode = dict(episodes_for({"season_number": 1})[0], air_date="2024-01-05")
        self.assertEqual(ui_details.facts(episode), [("Aired", "January 5, 2024")])
        self.assertEqual(ui_details.facts({"type": "movie", "title": "Same", "original_title": "Same"}), [])

    def test_sections_stack_cast_trailers_related_then_details(self):
        self.app.similar.return_value = [{"content_id": "movie:9", "type": "movie", "title": "Other"}]
        item = self.trailer_item()
        item.update(cast=[{"name": "Actor One"}], studios=["Example Studio"])
        window = self.window(item)
        window.onInit()
        self.assertEqual(window.available_zones(), ["buttons", "cast", "extras", "similar", "facts"])
        self.assertEqual((window.cast_top, window.extras_top, window.similar_top, window.facts_top),
                         (700, 1100, 1500, 1960))
        offsets = []
        for _ in range(4):
            window.onAction(Action(DOWN))
            offsets.append((window.focus, window.scroll_offset))
        self.assertEqual(offsets, [(530, 560), (560, 960), (540, 1360), (570, 1820)])

    # ------------------------------------------------------------ spoilers
    def test_hide_spoilers_blanks_unwatched_episode_stills_and_synopsis(self):
        self.app.options.return_value["hide_spoilers"] = True

        def episodes(season):
            result = episodes_for(season)
            result[0]["user_data"] = {"played": True}
            result[1]["user_data"] = {"position_seconds": 30, "is_in_progress": True}
            for episode in result:
                episode["still_url"] = "https://img.example/{}.jpg".format(episode["content_id"])
            return result

        self.app.episodes.side_effect = episodes
        window = self.series_window()
        entries = window.getControl(520).addItems.call_args.args[0]
        self.assertNotEqual(entries[0].art.get("thumb"), "")
        self.assertNotEqual(entries[1].art.get("thumb"), "")
        self.assertEqual(entries[2].art, {"thumb": "", "poster": "", "fanart": ""})
        self.assertEqual(entries[2].properties["silo.plot"], "")
        self.assertEqual(entries[0].properties["silo.plot"], "Episode 1")
        window.getControl(520).getSelectedPosition.return_value = 2
        window.onFocus(520)
        self.assertEqual(window.properties["silo.title"], "CHAPTER 3")
        self.assertEqual(window.properties["silo.plot"], "")
        window.getControl(520).getSelectedPosition.return_value = 1
        window.onAction(Action(LEFT))
        self.assertEqual(window.properties["silo.plot"], "Episode 2")

    def test_spoilers_show_when_the_setting_is_off(self):
        window = self.series_window()
        entries = window.getControl(520).addItems.call_args.args[0]
        self.assertEqual(entries[2].properties["silo.plot"], "Episode 3")
        window.getControl(520).getSelectedPosition.return_value = 2
        window.onFocus(520)
        self.assertEqual(window.properties["silo.plot"], "Episode 3")

    def test_unwatched_rule_matches_android(self):
        self.assertTrue(ui_details.is_unwatched({}))
        self.assertTrue(ui_details.is_unwatched({"user_data": {"played": False, "position_seconds": 0}}))
        self.assertFalse(ui_details.is_unwatched({"user_data": {"played": True}}))
        self.assertFalse(ui_details.is_unwatched({"user_state": {"played": True}}))
        self.assertFalse(ui_details.is_unwatched({"user_data": {"is_in_progress": True}}))
        self.assertFalse(ui_details.is_unwatched({"user_data": {"position_seconds": 12}}))

    def test_media_info_without_a_version_or_tracks(self):
        self.assertEqual(ui_details.media_info_text(None), "No media details are available.")
        text = ui_details.media_info_text({"file_id": "f", "file_name": "Example.mkv", "codec_video": "h264",
                                           "codec_audio": "aac", "resolution": "1080p", "hdr": False})
        self.assertIn("• H.264 · 1080p", text)
        self.assertIn("• AAC", text)
        self.assertNotIn("Subtitles", text)

    def test_media_info_leads_with_the_file_name_only_when_the_server_sends_it(self):
        version = {"file_id": "81234", "container": "mkv", "resolution": "1080p", "codec_video": "h264",
                   "codec_audio": "aac"}
        named = ui_details.media_info_text(dict(version, file_name="Example.2020.1080p.WEB-DL.x264-GROUP.mkv"))
        self.assertEqual(named.splitlines()[0], "Example.2020.1080p.WEB-DL.x264-GROUP.mkv")
        self.assertNotIn("File name:", named)
        # Silo keeps the name from accounts that may not curate metadata: no made-up "File 81234".
        hidden = ui_details.media_info_text(version)
        self.assertEqual(hidden.splitlines()[0], "MKV · 1080p")
        self.assertNotIn("81234", hidden)
        self.assertNotIn("File name", hidden)
        self.assertEqual(hidden.splitlines()[-1], "• AAC")

    def test_file_label_without_a_file_name_shows_the_quality_alone(self):
        item = movie_item()
        del item["versions"][0]["file_name"]
        window = self.window(item)
        window.update_file_selection()
        self.assertEqual(window.properties["silo.file_label"], "File: 2160p · HDR")

    def test_back_closes_window(self):
        window = self.window(movie_item())
        window.onAction(Action(92))
        self.assertTrue(window.closed)


def box_set_found(count=3, played=()):
    return {"box_set": {"id": "1241", "library_id": "2", "title": "Example Box Set", "overview": "Films.",
                        "poster_url": "", "backdrop_url": "/artwork/b.jpg", "movie_count": count,
                        "played_count": len(played), "first_year": 2001, "last_year": 2011},
            "items": [{"content_id": "movie:{}".format(index), "type": "movie", "title": "Film {}".format(index),
                       "user_state": {"played": index in played}} for index in range(1, count + 1)]}


def next_up_detail(content_id="episode:1-2", position=300):
    number = int(content_id.rsplit("-", 1)[1])
    episode = dict(episodes_for({"season_number": 1})[number - 1], series_id="series:1", series_title="Example Show",
                   versions=movie_item(multiple=True)["versions"],
                   user_data={"position_seconds": position, "duration_seconds": 2520, "last_file_id": "file-a"})
    episode["versions"][0]["audio_tracks"] = [{"language": "eng", "codec": "ac3", "channels": 6},
                                              {"language": "fre", "codec": "aac", "channels": 2}]
    episode["versions"][0]["subtitle_tracks"] = [{"index": 3, "language": "eng", "external": False}]
    return episode


class NextUpControlsTests(unittest.TestCase):
    """A series or season page acts on its next-up episode: Start over, Version, Audio and
    Subtitles bind to that episode's own detail (Android nextUpPlaybackDetail)."""

    setUp = DetailsWindowTests.setUp
    window = DetailsWindowTests.window

    def open(self, detail=None, item=None, children=SEASONS):
        self.app.client.item.side_effect = lambda content_id, **params: (
            detail if detail is not None else next_up_detail(content_id))
        window = self.window(item or series_item(), children)
        window.onInit()
        return window

    def test_the_series_page_offers_start_over_and_choosers_for_its_next_up_episode(self):
        window = self.open()
        self.app.client.item.assert_called_once_with("episode:1-2")
        self.assertEqual(window.visible_buttons, [105, 104, 103, 110, 106] + MARKS)
        self.assertEqual(window.properties["silo.continue_label"], "Resume S1:E2")
        self.assertEqual(window.properties["silo.playable"], "")  # The series has no Play capsule of its own.
        self.assertEqual(window.properties["silo.choosers"], "true")
        self.assertEqual(window.properties["silo.resume"], "true")
        self.assertEqual(window.selected_file_id, "file-a")
        window.onFocus(103)
        self.assertTrue(window.properties["silo.hint"].startswith("Version: "))

    def test_combined_episode_labels_follow_the_file_selected_for_playback(self):
        detail = next_up_detail()
        detail["versions"][0].update(multi_episode_start=2, multi_episode_end=3)
        window = self.open(detail)
        self.assertEqual(window.continue_label, "Resume S1:E2–E3")
        window.selected_file_id = "file-b"
        window.update_next_up_label()
        self.assertEqual(window.continue_label, "Resume S1:E2")
        episode = dict(detail, episode_number_end=3, spanned_episodes=[{"episode_number": 3, "title": "Part Two"}])
        caption, _ = ui_details.present.episode_caption(episode)
        self.assertEqual(caption, "S01E02–E03 · Chapter 2 / Part Two")

    def test_next_up_and_start_over_play_the_episode_with_the_pages_choices(self):
        window = self.open()
        self.app.choose_subtitle.return_value = 0
        window.onClick(106)
        self.app.play.return_value = "file-a"
        self.app.refresh_item.side_effect = lambda item, file_id=None: (
            series_item(play_content_id="episode:1-3") if item.get("type") == "series" else item)
        window.onClick(105)
        self.app.play_next.assert_not_called()
        played, kwargs = self.app.play.call_args.args[0], self.app.play.call_args.kwargs
        self.assertEqual(played["content_id"], "episode:1-2")
        self.assertEqual((kwargs["resume"], kwargs["file_id"], kwargs["subtitle_index"]), (None, "file-a", 0))
        # After playback the page reads the series again and moves on to its new next-up episode.
        self.assertEqual(self.app.client.item.call_args.args[0], "episode:1-3")
        self.assertEqual(window.properties["silo.continue_label"], "Resume S1:E3")
        window.onClick(104)
        self.assertEqual(self.app.play.call_args.args[0]["content_id"], "episode:1-3")
        self.assertIs(self.app.play.call_args.kwargs["resume"], False)

    def test_version_picks_a_file_of_the_next_up_episode(self):
        window = self.open()
        self.app.choose_file.return_value = "file-b"
        self.app.refresh_item.side_effect = lambda item, file_id=None: item
        window.onClick(103)
        self.assertEqual(self.app.choose_file.call_args.args[0]["content_id"], "episode:1-2")
        self.assertEqual(window.selected_file_id, "file-b")
        self.app.refresh_item.assert_any_call(next_up_detail(), "file-b")
        self.app.play.return_value = "file-b"
        window.onClick(105)
        self.assertEqual(self.app.play.call_args.kwargs["file_id"], "file-b")

    def test_a_season_page_acts_on_its_next_up_episode_too(self):
        season = {"content_id": "season:1", "type": "season", "season_number": 1, "title": "Season 1",
                  "play_content_id": "episode:1-2", "series_id": "series:1"}
        window = self.open(item=season, children=episodes_for({"season_number": 1}))
        self.assertEqual(window.visible_buttons, [105, 104, 103, 110, 106] + MARKS)
        self.assertEqual(window.properties["silo.continue_label"], "Resume E2")

    def test_ok_on_an_episode_card_plays_it_at_once(self):
        window = self.open()
        window.getControl(ui_details.EPISODES).getSelectedPosition.return_value = 2
        self.app.playback_item.return_value = next_up_detail("episode:1-3")
        self.app.play.return_value = "file-a"
        window.onClick(ui_details.EPISODES)
        self.app.open_item.assert_not_called()
        played, kwargs = self.app.play.call_args.args[0], self.app.play.call_args.kwargs
        self.assertEqual(played["content_id"], "episode:1-3")
        # Another episode starts from its own defaults; the page's choices are the next-up episode's.
        self.assertEqual(kwargs, {"fresh": True})
        self.app.playback_item.assert_called_once_with(window.episodes[2])

    def test_ok_on_the_next_up_episodes_card_carries_the_pages_choices(self):
        window = self.open()
        self.app.choose_subtitle.return_value = 0
        window.onClick(106)
        window.getControl(ui_details.EPISODES).getSelectedPosition.return_value = 1  # episode:1-2
        self.app.play.return_value = "file-a"
        window.onClick(ui_details.EPISODES)
        self.assertEqual(self.app.play.call_args.args[0]["content_id"], "episode:1-2")
        self.assertEqual(self.app.play.call_args.kwargs["subtitle_index"], 0)
        self.assertEqual(self.app.play.call_args.kwargs["file_id"], "file-a")

    def test_without_the_episodes_detail_next_up_plays_as_before(self):
        for detail in ({"content_id": "episode:other", "type": "episode"}, OSError("offline")):
            with self.subTest(detail=type(detail).__name__):
                self.app.reset_mock()
                self.app.guard.side_effect = lambda callback: callback()
                if isinstance(detail, Exception):
                    self.app.client.item.side_effect = detail
                    window = self.window(series_item(), SEASONS)
                    window.onInit()
                else:
                    window = self.open(detail)
                self.assertEqual(window.visible_buttons, [105] + MARKS)
                self.assertEqual(window.properties["silo.choosers"], "")
                window.onClick(105)
                self.app.play_next.assert_called_once_with(window.item)


class WatchPartyEntryTests(unittest.TestCase):
    """More offers the Watch Party entries for the title on screen (Android TvWatchPartyDetailEntry):
    ui_party.title_entries decides which (Watch Party, Add to party, Play for everyone or Suggest
    to Party); the page asks for them through the application, with the server's support."""

    setUp = DetailsWindowTests.setUp
    window = DetailsWindowTests.window
    choose_more = DetailsWindowTests.choose_more
    HOSTING = {"guest": True, "host": True, "lobby_ready": True}

    def entries(self, label="Watch Party"):
        self.asked, self.ran = [], []

        def open_screen(screen, **kwargs):
            if screen != "party_entries":
                return None
            self.asked.append(kwargs)
            return [(label, lambda: self.ran.append(label))] if label else []

        self.app.open_screen.side_effect = open_screen

    def test_a_movie_page_offers_the_movie_in_the_version_on_screen(self):
        self.entries()
        with patch.object(ui_details.svc_party, "support", return_value=self.HOSTING):
            window = self.window(movie_item(multiple=True))
            window.onInit()
            self.choose_more(window, "Watch Party")
        self.assertEqual(self.menu[0], "Watch Party")
        self.assertEqual(self.ran, ["Watch Party"])
        self.assertEqual(self.asked[-1], {"item": window.item, "file_id": "file-a", "support": self.HOSTING})

    def test_a_series_page_offers_its_next_up_episode(self):
        self.entries("Suggest to Party")
        self.app.client.item.side_effect = lambda content_id, **params: next_up_detail(content_id)
        with patch.object(ui_details.svc_party, "support", return_value=self.HOSTING):
            window = self.window(series_item(), SEASONS)
            window.onInit()
            self.choose_more(window, "Suggest to Party")
        self.assertEqual((self.asked[-1]["item"]["content_id"], self.asked[-1]["file_id"]), ("episode:1-2", "file-a"))
        self.assertEqual(self.ran, ["Suggest to Party"])

    def test_no_entry_when_there_is_none(self):
        self.entries(None)
        with patch.object(ui_details.svc_party, "support", return_value=dict(self.HOSTING, host=False)):
            window = self.window(movie_item())
            window.onInit()
            self.choose_more(window, "nothing")
        self.assertNotIn("Watch Party", self.menu)


class EpisodeRailTests(unittest.TestCase):
    """The episode row runs on into the next and previous season (Android's episode carousel)."""

    setUp = DetailsWindowTests.setUp
    window = DetailsWindowTests.window

    def open(self, **extra):
        window = self.window(series_item(**extra), SEASONS)
        rail = window.getControl(ui_details.EPISODES)
        selection = {"position": 0}
        rail.getSelectedPosition.side_effect = lambda: selection["position"]
        rail.selectItem.side_effect = lambda index: selection.__setitem__("position", index)
        window.onInit()
        window.focus_id = ui_details.EPISODES
        return window, selection

    def press(self, window, selection, action, position=None):
        if position is not None:
            selection["position"] = position  # Kodi has already moved the selection.
        window.onAction(Action(action))

    def test_right_past_a_seasons_last_episode_opens_the_next_seasons_first(self):
        window, selection = self.open()
        self.assertEqual((window.season_index, selection["position"]), (0, 1))  # Next up: S1 E2.
        self.press(window, selection, RIGHT, 2)  # Onto the last episode: still season 1.
        self.assertEqual(window.season_index, 0)
        self.press(window, selection, RIGHT)  # Right again at the end.
        self.assertEqual(window.season_index, 1)
        window.getControl(ui_details.SEASONS).selectItem.assert_called_with(1)
        self.assertEqual(selection["position"], 0)
        self.assertEqual(window.episodes[0]["content_id"], "episode:2-1")
        self.assertEqual(window.properties["silo.title"], "CHAPTER 1")

    def test_left_past_a_seasons_first_episode_opens_the_previous_seasons_last(self):
        window, selection = self.open(play_season_number=2, play_content_id="episode:2-1")
        self.assertEqual((window.season_index, selection["position"]), (1, 0))
        self.press(window, selection, LEFT)
        self.assertEqual(window.season_index, 0)
        self.assertEqual(selection["position"], 2)
        self.assertEqual(window.episodes[2]["content_id"], "episode:1-3")

    def test_the_row_stops_at_the_ends_and_passes_over_empty_seasons(self):
        window, selection = self.open()
        self.press(window, selection, LEFT, 0)  # Onto the first episode of the first season.
        self.press(window, selection, LEFT)
        self.assertEqual(window.season_index, 0)
        self.app.episodes.side_effect = lambda season: [] if season["season_number"] == 2 else episodes_for(season)
        window.episode_cache.clear()
        self.press(window, selection, RIGHT, 2)
        self.press(window, selection, RIGHT)
        self.assertEqual(window.season_index, 2)  # Season 2 is empty; Specials come next.
        self.assertEqual(window.episodes[0]["content_id"], "episode:0-1")
        self.press(window, selection, RIGHT, 2)
        self.press(window, selection, RIGHT)
        self.assertEqual(window.season_index, 2)  # Specials are the last capsule.


class CardMenuTests(unittest.TestCase):
    """Long-press on an episode card or a box set page's movie (Android TvMediaCardContextMenu)."""

    setUp = DetailsWindowTests.setUp
    window = DetailsWindowTests.window

    def long_press(self, window, control_id, choice):
        window.focus_id = control_id
        self.app.dialog.contextmenu.return_value = choice
        window.onAction(Action(117))
        return self.app.dialog.contextmenu.call_args.args[0] if self.app.dialog.contextmenu.called else None

    def test_an_episode_card_marks_watched_or_favorite_or_opens_its_page(self):
        self.app.client.item.side_effect = lambda content_id, **params: next_up_detail(content_id)
        self.app.refresh_item.side_effect = lambda item, file_id=None: item
        window = self.window(series_item(), SEASONS)
        window.onInit()
        window.getControl(ui_details.EPISODES).getSelectedPosition.return_value = 2
        labels = self.long_press(window, ui_details.EPISODES, 0)
        self.assertEqual(labels, ["Mark as watched", "Add to favorites", "Go to episode"])
        self.app.client.request.assert_any_call("POST", "/watched/episode%3A1-3")
        self.app.refresh_item.assert_any_call(series_item())  # The series' progress and next-up follow.
        self.long_press(window, ui_details.EPISODES, 1)
        self.app.client.request.assert_any_call("PUT", "/favorites/episode%3A1-3")
        self.long_press(window, ui_details.EPISODES, 2)
        self.app.open_item.assert_called_once_with(window.episodes[2])

    def test_a_long_press_off_the_cards_opens_nothing(self):
        window = self.window(movie_item())
        window.onInit()
        self.assertIsNone(self.long_press(window, ui_details.PLAY, 0))

    def test_a_box_set_movie_can_be_marked_and_the_page_follows(self):
        window = ui_details.BoxSetWindow("SiloDetails.xml", ".")
        window.application, window.box_set_id, window.library_id = self.app, "1241", "2"
        window.found = box_set_found(played=(1,))
        window.onInit()
        window.getControl(ui_details.BOXSET).getSelectedPosition.return_value = 1
        with patch.object(ui_details.svc_boxsets, "load", return_value=box_set_found(played=(1, 2))) as load:
            labels = self.long_press(window, ui_details.BOXSET, 0)
        self.assertEqual(labels, ["Mark as watched", "Add to watchlist", "Add to favorites"])
        self.app.client.request.assert_any_call("POST", "/watched/movie%3A2")
        load.assert_called_once_with(self.app.client, "1241", "2")
        self.assertEqual(window.properties["silo.play_label"], "Continue · Film 3")


def collection_card(number, count=8):
    return {"id": "k{}".format(number), "type": "collection", "kind": "library", "library_id": "2",
            "title": "Example Franchise {}".format(number), "overview": "", "poster_url": "/p{}.jpg".format(number),
            "backdrop_url": "", "count": count}


def preview_titles(count=2):
    return [{"content_id": "movie:{}".format(index), "type": "movie", "title": "Other {}".format(index)}
            for index in range(10, 10 + count)]


class CollectionsRowTests(unittest.TestCase):
    """The collections row on a movie or series page (Android TvItemCollectionsRow)."""

    setUp = DetailsWindowTests.setUp
    window = DetailsWindowTests.window

    def open(self, item, found, children=()):
        self.item_collections.return_value = found
        window = self.window(item, children)
        window.onInit()
        return window

    def entries(self, window):
        return window.getControl(ui_details.COLLECTIONS).addItems.call_args[0][0]

    def test_one_collection_shows_its_other_titles_then_explore_all(self):
        window = self.open(movie_item(), {"cards": [collection_card(1)], "preview": preview_titles()})
        self.item_collections.assert_called_once_with(self.app.client, "movie:1")
        entries = self.entries(window)
        self.assertEqual([entry.label for entry in entries], ["Other 10", "Other 11", "Explore all"])
        self.assertEqual(entries[2].properties["silo.explore"], "true")
        self.assertEqual(entries[2].label2, "8 titles")
        self.assertEqual(window.properties["silo.collections_title"], "Example Franchise 1")
        self.assertEqual(window.properties["silo.has_collections"], "true")
        self.assertIn("collections", window.available_zones())

    def test_several_collections_or_no_preview_show_an_also_in_row(self):
        for found in ({"cards": [collection_card(1), collection_card(2, 3)], "preview": []},
                      {"cards": [collection_card(1)], "preview": []}):
            with self.subTest(cards=len(found["cards"])):
                window = self.open(movie_item(), found)
                entries = self.entries(window)
                self.assertEqual([entry.label for entry in entries], [card["title"] for card in found["cards"]])
                self.assertEqual(entries[0].label2, "8 titles")
                self.assertEqual(entries[0].art["poster"], "https://img.example//p1.jpg/poster")
                self.assertEqual(window.properties["silo.collections_title"], "Also in")

    def test_cards_open_titles_and_collections(self):
        card = collection_card(1)
        window = self.open(movie_item(), {"cards": [card], "preview": preview_titles()})
        row = window.getControl(ui_details.COLLECTIONS)
        row.getSelectedPosition.return_value = 1
        window.onClick(ui_details.COLLECTIONS)
        self.app.open_item.assert_called_once_with(preview_titles()[1])
        row.getSelectedPosition.return_value = 2  # Explore all
        window.onClick(ui_details.COLLECTIONS)
        self.app.open_screen.assert_called_once_with("collection", collection=card)
        other = collection_card(2)
        window = self.open(movie_item(), {"cards": [card, other], "preview": []})
        window.getControl(ui_details.COLLECTIONS).getSelectedPosition.return_value = 1
        window.onClick(ui_details.COLLECTIONS)
        self.app.open_screen.assert_called_with("collection", collection=other)

    def test_only_movies_and_series_ask_and_an_empty_or_failed_read_hides_the_row(self):
        episode = dict(episodes_for({"season_number": 1})[0], series_id="series:1")
        window = self.open(episode, {"cards": [collection_card(1)], "preview": []})
        self.item_collections.assert_not_called()
        self.assertEqual(window.properties["silo.has_collections"], "")
        for found in (None, {"cards": [], "preview": []}):
            window = self.open(movie_item(), found)
            self.assertEqual(window.properties["silo.has_collections"], "")
            self.assertNotIn("collections", window.available_zones())
        self.item_collections.side_effect = OSError("offline")
        window = self.open(movie_item(), None)
        self.assertEqual(window.properties["silo.has_collections"], "")

    def test_a_series_shows_the_row_under_its_cast_and_a_movie_under_its_box_set(self):
        found = {"cards": [collection_card(1)], "preview": preview_titles()}
        series = self.open(series_item(cast=[{"name": "Actor One"}]), found, SEASONS)
        self.assertEqual(series.available_zones(), ["buttons", "seasons", "episodes", "cast", "collections"])
        series.getControl(ui_details.COLLECTIONS_GROUP).setPosition.assert_called_with(
            0, ui_details.SECTIONS_TOP_SERIES + ui_details.CAST_HEIGHT)
        self.app.box_sets_on.return_value = True
        self.app.similar.return_value = [{"content_id": "movie:9", "type": "movie", "title": "Other"}]
        with patch.object(ui_details.svc_boxsets, "for_item", return_value=box_set_found()):
            movie = self.open(dict(movie_item(), content_id="movie:2", cast=[{"name": "Actor One"}]), found)
        self.assertEqual(movie.available_zones(), ["buttons", "cast", "boxset", "collections", "similar"])
        movie.getControl(ui_details.COLLECTIONS_GROUP).setPosition.assert_called_with(
            0, ui_details.SECTIONS_TOP + ui_details.CAST_HEIGHT + ui_details.BOXSET_HEIGHT)
        movie.getControl(ui_details.SIMILAR_GROUP).setPosition.assert_called_with(
            0, ui_details.SECTIONS_TOP + ui_details.CAST_HEIGHT + ui_details.BOXSET_HEIGHT
            + ui_details.COLLECTIONS_HEIGHT)


class BoxSetTests(unittest.TestCase):
    """A movie's box set row and the box set page (Android TvBoxSetRow and TvBoxSetScreen)."""

    setUp = DetailsWindowTests.setUp
    window = DetailsWindowTests.window
    series_window = DetailsWindowTests.series_window

    def movie_window(self, content_id="movie:2", found=None):
        self.app.box_sets_on.return_value = True
        item = dict(movie_item(), content_id=content_id)
        with patch.object(ui_details.svc_boxsets, "for_item", return_value=found or box_set_found()) as for_item:
            window = self.window(item)
            window.onInit()
        for_item.assert_called_once_with(self.app.client, content_id)
        return window

    def test_a_movie_shows_its_box_set_between_extras_and_similar(self):
        window = self.movie_window()
        entries = window.getControl(ui_details.BOXSET).addItems.call_args[0][0]
        self.assertEqual([entry.label for entry in entries], ["Film 1", "Film 2", "Film 3", "Explore all"])
        self.assertEqual([entry.properties.get("silo.marked") for entry in entries[:3]], ["", "true", ""])
        self.assertEqual(entries[3].properties["silo.explore"], "true")
        self.assertEqual(entries[3].label2, "3 films")
        window.getControl(ui_details.BOXSET).selectItem.assert_called_with(1)  # the film on screen
        self.assertEqual(window.properties["silo.boxset_title"], "Example Box Set")
        self.assertEqual(window.properties["silo.has_boxset"], "true")
        self.assertEqual(ui_details.ZONES.index("boxset"), ui_details.ZONES.index("extras") + 1)
        # A movie's collections row sits between its box set and More like this.
        self.assertEqual(ui_details.ZONES.index("collections"), ui_details.ZONES.index("boxset") + 1)
        self.assertEqual(ui_details.ZONES.index("similar"), ui_details.ZONES.index("collections") + 1)
        self.assertIn("boxset", window.available_zones())
        window.getControl(ui_details.BOXSET_GROUP).setPosition.assert_called_with(0, ui_details.SECTIONS_TOP)
        window.similar = [{"content_id": "movie:9", "type": "movie"}]
        window.layout_sections()
        window.getControl(ui_details.SIMILAR_GROUP).setPosition.assert_called_with(
            0, ui_details.SECTIONS_TOP + ui_details.BOXSET_HEIGHT)

    def test_box_set_cards_open_movies_and_explore_all_opens_the_box_set(self):
        window = self.movie_window()
        row = window.getControl(ui_details.BOXSET)
        row.getSelectedPosition.return_value = 1  # the film on screen: nothing to open
        window.onClick(ui_details.BOXSET)
        self.app.open_item.assert_not_called()
        row.getSelectedPosition.return_value = 2
        window.onClick(ui_details.BOXSET)
        self.app.open_item.assert_called_once_with(box_set_found()["items"][2])
        row.getSelectedPosition.return_value = 3
        window.onClick(ui_details.BOXSET)
        self.app.open_screen.assert_called_once_with("box_set", box_set_id="1241", library_id="2")

    def test_no_box_set_request_without_box_sets_or_for_other_kinds(self):
        with patch.object(ui_details.svc_boxsets, "for_item") as for_item:
            window = self.window(movie_item())
            window.onInit()
            self.app.box_sets_on.return_value = True
            self.series_window()
        for_item.assert_not_called()
        self.assertEqual(window.properties["silo.has_boxset"], "")
        self.assertNotIn("boxset", window.available_zones())

    def test_a_failed_box_set_read_leaves_the_row_hidden(self):
        self.app.box_sets_on.return_value = True
        with patch.object(ui_details.svc_boxsets, "for_item", side_effect=OSError("offline")):
            window = self.window(movie_item())
            window.onInit()
        self.assertEqual(window.properties["silo.has_boxset"], "")

    def box_set_window(self, found=None):
        window = ui_details.BoxSetWindow("SiloDetails.xml", ".")
        window.application, window.box_set_id, window.library_id = self.app, "1241", "2"
        window.found = found or box_set_found(played=(1,))
        window.onInit()
        return window

    def test_the_box_set_page_shows_facts_play_and_its_movies(self):
        window = self.box_set_window()
        self.assertEqual(window.properties["silo.title"], "EXAMPLE BOX SET")
        self.assertEqual(window.properties["silo.meta"], "Box set · 3 films · 2001 – 2011 · 1 of 3 watched")
        self.assertEqual(window.properties["silo.play_label"], "Continue · Film 2")
        self.assertEqual(window.properties["silo.playable"], "true")
        self.assertEqual(window.properties["silo.marks"], "")
        self.assertEqual(window.properties["silo.boxset_title"], "Movies")
        self.assertEqual(window.focusable_buttons, [ui_details.PLAY])
        self.assertEqual(window.focus, ui_details.PLAY)
        entries = window.getControl(ui_details.BOXSET).addItems.call_args[0][0]
        self.assertEqual([entry.label for entry in entries], ["Film 1", "Film 2", "Film 3"])  # no Explore all
        self.assertEqual(window.available_zones(), ["buttons", "boxset"])

    def test_play_starts_the_next_movie_and_the_page_follows(self):
        window = self.box_set_window()
        self.app.client.item.return_value = {"content_id": "movie:2", "type": "movie"}
        after = box_set_found(played=(1, 2))
        with patch.object(ui_details.svc_boxsets, "load", return_value=after) as load:
            window.onClick(ui_details.PLAY)
        self.app.client.item.assert_called_once_with("movie:2")
        self.app.play.assert_called_once_with({"content_id": "movie:2", "type": "movie"})
        load.assert_called_once_with(self.app.client, "1241", "2")
        self.assertEqual(window.properties["silo.play_label"], "Continue · Film 3")
        self.assertEqual(window.properties["silo.meta"], "Box set · 3 films · 2001 – 2011 · 2 of 3 watched")

    def test_a_movie_card_opens_the_movie_and_keeps_its_place(self):
        window = self.box_set_window()
        row = window.getControl(ui_details.BOXSET)
        row.getSelectedPosition.return_value = 2
        with patch.object(ui_details.svc_boxsets, "load", return_value=box_set_found()):
            window.onClick(ui_details.BOXSET)
        self.app.open_item.assert_called_once_with(box_set_found(played=(1,))["items"][2])
        row.selectItem.assert_called_with(2)

    def test_opening_an_unavailable_box_set_explains_why(self):
        for outcome in (ui_details.ApiError(404, "Not found"), {"box_set": None}):
            self.app.reset_mock()
            effect = outcome if isinstance(outcome, Exception) else None
            with patch.object(ui_details.svc_boxsets, "load", side_effect=effect, return_value=None), \
                    patch.object(ui_details, "BoxSetWindow") as window_class:
                ui_details.open_box_set(self.app, "1241", "2")
            self.app.dialog.ok.assert_called_once_with("Box set", ui_details.BOX_SET_UNAVAILABLE)
            window_class.assert_not_called()
        with patch.object(ui_details.svc_boxsets, "load", side_effect=ui_details.ApiError(500, "Broken")):
            with self.assertRaises(ui_details.ApiError):
                ui_details.open_box_set(self.app, "1241", "2")

    def test_opening_a_box_set_shows_its_window(self):
        with patch.object(ui_details.svc_boxsets, "load", return_value=box_set_found()), \
                patch.object(ui_details, "BoxSetWindow") as window_class:
            ui_details.open_box_set(self.app, "1241", "2")
        window = window_class.return_value
        self.assertEqual((window.box_set_id, window.library_id), ("1241", "2"))
        window.doModal.assert_called_once()


class DetailsSkinTests(unittest.TestCase):
    def setUp(self):
        self.tree = ET.parse(SKIN)
        self.controls = {int(node.attrib["id"]): node for node in self.tree.iter("control") if "id" in node.attrib}

    def test_generated_skin_is_current(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        try:
            generator = importlib.import_module("skin_details")
        finally:
            sys.path.pop(0)
        self.assertEqual(SKIN.read_text(encoding="utf-8"), generator.build())

    def test_synopsis_scrolls_through_long_text_by_itself(self):
        scroll = self.controls[1240].find("autoscroll")
        self.assertIsNotNone(scroll)
        self.assertEqual((scroll.text, scroll.get("delay"), scroll.get("time"), scroll.get("repeat")),
                         ("true", "2000", "2000", "10000"))

    def test_capsule_text_never_scrolls_inside_its_button(self):
        # A Kodi button pads its label by textoffsetx on both sides, which left "Play" 22 px.
        for control_id, prop in ((ui_details.PLAY, "silo.play_label"), (ui_details.NEXT_UP, "silo.continue_label")):
            self.assertEqual(self.controls[control_id].findtext("label") or "", "", control_id)
            captions = [node for node in self.controls[1300 + control_id].iter("control")
                        if node.get("type") == "label" and prop in (node.findtext("label") or "")]
            self.assertEqual(len(captions), 3, control_id)  # Idle, focused and disabled colours.
            for caption in captions:
                self.assertEqual(caption.findtext("left"), "74")
                self.assertNotEqual(caption.findtext("scroll"), "true")
        for text in ("Play", "Resume 1:15", "Resume 1:06:40", "Resume S12:E24"):
            self.assertGreaterEqual(ui_details.capsule_width(text) - 74, 15 * len(text), text)

    def test_ids_are_unique_and_cover_the_controller(self):
        ids = [int(node.attrib["id"]) for node in self.tree.iter("control") if "id" in node.attrib]
        self.assertEqual(len(ids), len(set(ids)))
        required = {100, 101, 103, 104, 105, 106, 107, 108, 109, 510, 520, 530, 540, 550, 560, 570, 1000, 3000,
                    4000, 4500, 5000, 6000, 1101, 1102, 1103, 1201, 1202, 1230}
        required |= {1300 + control_id for control_id in ui_details.BUTTON_ORDER}
        required |= {ui_details.BADGE + slot for slot in range(ui_details.MAX_BADGES)}
        self.assertTrue(required.issubset(ids), required - set(ids))
        for direction in ("onleft", "onright", "onup", "ondown"):
            for node in self.tree.iter(direction):
                self.assertIn(int(node.text), ids)

    def test_every_texture_exists(self):
        names = set()
        for node in self.tree.iter():
            if node.tag.startswith("texture") or node.tag.endswith("texture"):
                if node.text and not node.text.startswith("$"):
                    names.add(node.text)
                if node.get("diffuse"):
                    names.add(node.get("diffuse"))
        self.assertIn("mask_details.png", names)
        for name in names:
            self.assertTrue((MEDIA / name).is_file(), name)

    def test_zone_controls_leave_up_and_down_to_python(self):
        for control_id in ui_details.BUTTON_ORDER + tuple(ui_details.ZONE_CONTROLS.values()):
            for direction in ("onup", "ondown"):
                self.assertEqual([int(node.text) for node in self.controls[control_id].findall(direction)],
                                 [control_id], (control_id, direction))

    def test_button_row_left_right_only_reaches_visible_enabled_buttons(self):
        def condition_matches(condition, visible, enabled):
            for term in condition.split(" + "):
                match = re.fullmatch(r"(!?)Control.Is(Visible|Enabled)\((\d+)\)", term)
                self.assertIsNotNone(match, term)
                negated, kind, target = match.groups()
                value = int(target) in (visible if kind == "Visible" else enabled)
                if value == bool(negated):
                    return False
            return True

        # Movie with resume (both preferences), plain movie, subtitles, series, and a movie without files.
        marks = {107, 108, 109}
        scenarios = (({100, 104, 103, 106}, set()), ({100, 101, 104}, set()), ({100}, set()),
                     ({100, 106}, set()), ({105}, set()), ({100, 106}, {100}), ({100, 104, 103, 106} | marks, set()),
                     ({105} | marks, set()), (marks, set()), ({100, 106} | marks, {100}))
        for visible, disabled in scenarios:
            enabled = visible - disabled
            for current in enabled:
                for direction in ("onleft", "onright"):
                    choices = self.controls[current].findall(direction)
                    target = next(int(node.text) for node in choices if not node.get("condition")
                                  or condition_matches(node.attrib["condition"], visible, enabled))
                    self.assertIn(target, enabled, (current, direction, visible))
            order = [control_id for control_id in ui_details.BUTTON_ORDER if control_id in enabled]
            for left, right in zip(order, order[1:]):
                choices = self.controls[left].findall("onright")
                target = next(int(node.text) for node in choices if not node.get("condition")
                              or condition_matches(node.attrib["condition"], visible, enabled))
                self.assertEqual(target, right)

    def test_toggle_buttons_draw_their_state_and_sections_show_only_with_content(self):
        text = SKIN.read_text(encoding="utf-8")
        self.assertIn("!String.IsEmpty(Window.Property(silo.in_watchlist))", text)
        self.assertIn("!String.IsEmpty(Window.Property(silo.favorite))", text)
        self.assertIn("icon_check.png", text)
        for name in ("silo.has_extras", "silo.has_facts", "silo.marks"):
            self.assertIn("!String.IsEmpty(Window.Property({}))".format(name), text)
        self.assertEqual(self.controls[560].findtext("orientation"), "horizontal")
        self.assertEqual(self.controls[570].findtext("orientation"), "vertical")
        fonts = {node.text for node in self.tree.iter("font")}
        self.assertTrue(fonts <= {"font_MainMenu", "font36_title", "font30_title", "font25_title", "font27",
                                  "font12", "font10", "font_flag"}, fonts)


if __name__ == "__main__":
    unittest.main()
