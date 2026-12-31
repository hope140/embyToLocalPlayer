import json
import os
import threading
import unittest
from unittest import mock

import utils.players as players


class _FakeMpv:
    def __init__(self, path):
        self.path = path
        self.native_chapters = []
        self.set_chapters = []
        self.chapter_event = threading.Event()
        self.callbacks = {}
        self.is_mpvnet = False

    def on_event(self, name):
        def register(callback):
            self.callbacks.setdefault(name, []).append(callback)
            return callback
        return register

    def command(self, command, *args):
        if (command, *args[:1]) == ('get_property', 'path'):
            return self.path
        if (command, *args[:1]) == ('get_property', 'chapter-list'):
            return self.native_chapters
        if command == 'set_property' and args[0] == 'chapter-list':
            self.native_chapters = args[1]
            self.set_chapters.append(args[1])
            self.chapter_event.set()
            return None
        if (command, *args[:1]) == ('get_property', 'command-list'):
            return []
        return None


class _PlaylistFakeMpv(_FakeMpv):
    def __init__(self, path, supports_index=True):
        super().__init__(path)
        self.supports_index = supports_index
        self.load_calls = []
        self.load_event = threading.Event()
        self.playlist_done = threading.Event()
        self.time_pos = 0.0
        self.time_pos_reads = 0
        self.auto_advance_time_pos = True
        self.time_pos_read_event = threading.Event()
        self.time_pos_error = None

    def command(self, command, *args):
        if command == 'get_property' and args == ('time-pos',):
            self.time_pos_read_event.set()
            if self.time_pos_error is not None:
                raise self.time_pos_error
            self.time_pos_reads += 1
            if self.auto_advance_time_pos:
                return 0.0 if self.time_pos_reads == 1 else 0.1
            return self.time_pos
        if command == 'get_property' and args == ('command-list',):
            if self.supports_index:
                return [{'name': 'loadfile', 'args': [{'name': 'index'}]}]
            return [{'name': 'loadfile', 'args': []}]
        if command == 'loadfile':
            self.load_calls.append(args)
            self.load_event.set()
            return None
        if command == 'script-message' and args == ('etlp-playlist-done',):
            self.playlist_done.set()
            return None
        return super().command(command, *args)


class PausedPlaylistTests(unittest.TestCase):
    @staticmethod
    def paused_player(position=0, **overrides):
        mpv = _PlaylistFakeMpv('episode.mkv')
        mpv._etlp_startup_media_path = mpv.path
        mpv.auto_advance_time_pos = False
        mpv.time_pos = position
        props = {'pause': True, 'idle-active': False, 'seeking': False, 'paused-for-cache': False,
                 'vo-configured': True, 'video-out-params': {'w': 160, 'h': 90}, **overrides}
        command = mpv.command

        def read(name, *args):
            if name == 'get_property' and args[0] in props:
                value = props[args[0]]
                return value() if callable(value) else value
            return command(name, *args)

        mpv.command = mock.Mock(side_effect=read)
        return mpv

    def test_loaded_paused_video_builds_playlist_without_touching_playback(self):
        for position in (0, 120):
            with self.subTest(position=position):
                mpv = self.paused_player(position)
                data = dict(media_title='first', item_id='1', media_path=mpv.path, sub_file=None)
                rows = [data, dict(data, media_title='next', item_id='2', media_path='next.mkv')]
                with mock.patch.object(players.configs.raw, 'getboolean', return_value=False), \
                        mock.patch.object(players, '_MPV_PLAYLIST_START_TIMEOUT_SECONDS', .25), \
                        mock.patch.object(players, '_MPV_PLAYLIST_START_POLL_SECONDS', .01):
                    players.playlist_add_mpv(mpv, data, eps_data=rows)
                    self.assertTrue(mpv.playlist_done.wait(1))
                self.assertEqual(2, mpv.time_pos_reads)
                self.assertTrue(mpv._etlp_positions_ready)
                self.assertEqual(['first', 'next'], mpv.mpv_playlist_titles)
                self.assertEqual(['next.mkv'], [args[0] for args in mpv.load_calls])
                self.assertFalse(any(c.args[0] in ('seek', 'set_property') for c in mpv.command.call_args_list))

    @staticmethod
    def wait(mpv):
        now = 0.
        def advance(dt):
            nonlocal now
            now += dt

        with mock.patch.object(players.time, 'monotonic', side_effect=lambda: now), \
                mock.patch.object(players.time, 'sleep', side_effect=advance):
            return players._wait_for_mpv_playback_start(mpv, timeout=.25)

    def test_pause_alone_or_unready_video_does_not_build_playlist(self):
        for prop, invalid in (('pause', False), ('seeking', True), ('seeking', None),
                              ('paused-for-cache', True), ('paused-for-cache', None),
                              ('idle-active', True), ('idle-active', None), ('vo-configured', False),
                              ('video-out-params', None), ('video-out-params', {'w': 1, 'h': 0}),
                              ('video-out-params', {'w': True, 'h': 90}), ('path', 'other.mkv')):
            with self.subTest(prop=prop, invalid=invalid):
                self.assertFalse(self.wait(self.paused_player(**{prop: invalid})))
        mpv = self.paused_player()
        mpv._etlp_startup_media_path = None
        self.assertFalse(self.wait(mpv))

    def test_paused_probe_needs_consecutive_finite_samples_and_rechecks_path(self):
        for invalid in (None, float('nan'), float('inf'), False):
            positions = iter((0, invalid, 0))
            self.assertFalse(self.wait(self.paused_player(**{'time-pos': lambda: next(positions)})))
        path = iter(('episode.mkv', 'other.mkv'))
        self.assertFalse(self.wait(self.paused_player(path=lambda: next(path, 'other.mkv'))))

    def test_advancing_playback_needs_only_position_and_survives_unavailable_pause_probe(self):
        mpv = self.paused_player()
        mpv.auto_advance_time_pos = True
        self.assertTrue(self.wait(mpv))
        self.assertEqual([mock.call('get_property', 'time-pos')] * 2, mpv.command.call_args_list)

        positions = iter((0, 0, .2))
        unavailable = mock.Mock(side_effect=players.MPVError('unavailable'))
        mpv = self.paused_player(**{'time-pos': lambda: next(positions), 'seeking': unavailable})
        self.assertTrue(self.wait(mpv))
        unavailable.assert_called_once()


class MpvStartupArgumentTests(unittest.TestCase):
    def _start_and_get_command(self, data):
        command = [r'C:\Program140\mpv\mpv.exe', 'http://127.0.0.1:58000/cd2/test']
        with mock.patch.object(players.subprocess, 'Popen') as popen, \
                mock.patch.object(players, 'activate_window_by_pid'), \
                mock.patch.object(players, 'init_player_instance', return_value=None), \
                mock.patch.object(players.configs, 'fullscreen', False), \
                mock.patch.object(players.configs, 'player_proxy', ''):
            players.mpv_player_start(
                cmd=command,
                media_title='Movie.mkv',
                mount_disk_mode=False,
                data=data,
                get_stop_sec=False,
            )
        return popen.call_args.args[0]

    def test_cd2_gateway_does_not_force_window_before_media_load(self):
        command = self._start_and_get_command({'use_strm_cd2_url': True})
        self.assertNotIn('--force-window=immediate', command)

    def test_ordinary_remote_http_keeps_eager_window(self):
        command = self._start_and_get_command({})
        self.assertIn('--force-window=immediate', command)

    def test_autocreate_playlist_is_disabled_for_etlp_managed_playlist(self):
        command = self._start_and_get_command({'use_strm_cd2_url': True})
        self.assertIn('--autocreate-playlist=no', command)

    def test_managed_player_does_not_idle_after_the_last_file(self):
        for cd2 in (False, True):
            with self.subTest(cd2=cd2):
                command = self._start_and_get_command({'use_strm_cd2_url': cd2})
                self.assertEqual([arg for arg in command if arg.startswith('--idle=')], ['--idle=once'])

    def test_mpvnet_uses_ipc_for_external_subtitles(self):
        player = _FakeMpv('ep.mkv')
        player.command = mock.Mock(wraps=player.command)
        command = ['MPVNET.EXE', 'ep.mkv']
        with mock.patch.object(players.subprocess, 'Popen'), \
                mock.patch.object(players, 'activate_window_by_pid'), \
                mock.patch.object(players, 'init_player_instance', return_value=player):
            result = players.mpv_player_start(command, sub_file='ep.srt', media_title='Episode',
                                              mount_disk_mode=True, data={})
        self.assertIs(result['mpv'], player)
        self.assertTrue(player.is_mpvnet)
        self.assertIn('--auto-load-folder=no', command)
        self.assertNotIn('--autocreate-playlist=no', command)
        self.assertIn('--idle=once', command)
        self.assertFalse(any(arg.startswith('--sub-files-toggle') for arg in command))
        player.command.assert_any_call('sub-add', 'ep.srt')

    def test_initial_intro_accounts_for_time_to_connect_without_overriding_resume_or_seek(self):
        for pos, start, chapters, expected in (
                (1.25, 0, [], True), (1.25, 1, [], False), (12.0, 0, [], False),
                (1.25, 0, [{'title': 'Chapter', 'time': 0}], False)):
            with self.subTest(position=pos, start=start, chapters=chapters):
                player = _FakeMpv('episode.mkv')
                data = dict(netloc='emby.example', user_id='u', SeriesId='series', SeasonId='season',
                            chapters=chapters)
                original = player.command

                def command(name, *args):
                    if name == 'get_property' and args == ('duration',):
                        return 1800
                    if name == 'get_property' and args == ('time-pos',):
                        return pos
                    return original(name, *args)

                player.command = mock.Mock(side_effect=command)
                with mock.patch.object(players.subprocess, 'Popen'), \
                        mock.patch.object(players, 'activate_window_by_pid'), \
                        mock.patch.object(players, 'init_player_instance', return_value=player), \
                        mock.patch.object(players.time, 'monotonic', side_effect=[100.0, 101.3]), \
                        mock.patch.dict(players._intro_offsets, {players._intro_key(data): 75.5}, clear=True):
                    players.mpv_player_start(['mpv.exe', 'episode.mkv'], start_sec=start,
                                             media_title='Episode', mount_disk_mode=True, data=data)
                seeks = [call.args for call in player.command.call_args_list if call.args[0] == 'seek']
                self.assertEqual(seeks, [('seek', 75.5, 'absolute')] if expected else [])

    def test_failed_ipc_with_remembered_speed_waits_for_player_exit(self):
        with mock.patch.object(players.subprocess, 'Popen') as start, \
                mock.patch.object(players, 'activate_window_by_pid'), \
                mock.patch.object(players, 'init_player_instance', return_value=None), \
                mock.patch.dict(players.mpv_play_speed, {'Movie': 1.5}):
            self.assertEqual(players.mpv_player_start(
                ['mpv.exe', 'movie.mkv'], media_title='Movie', data={}), {'mpv': None})
        start.return_value.wait.assert_called_once_with()

    def test_ipc_playlist_debug_data_redacts_paths_commands_urls_and_headers(self):
        payload = {
            'Episode 1': {
                'media_title': 'Episode 1',
                'order': 3,
                'media_path': 'http://127.0.0.1:58000/cd2/n?X-Emby-Token=EMBYSECRET',
                'source_path': 'https://plex.example/video?X-Plex-Token=PLEXSECRET',
                'mpv_cmd': ['loadfile', 'https://media.example/v?api_key=APISECRET'],
                'options': 'Authorization=Bearer AUTHSECRET',
                'api_key': 'APISECRET',
                'headers': {
                    'Authorization': 'Bearer AUTHSECRET',
                    'Cookie': 'session=COOKIESECRET',
                },
                'play_session_id': 'SESSIONSECRET',
                'nested': {
                    'title': 'Keep this title',
                    'url': 'https://media.example/v?Cookie=COOKIESECRET&ok=yes',
                    'token': 'TOKENSECRET',
                },
            },
        }
        encoded = json.dumps(players.redact_playlist_data_for_ipc(payload), ensure_ascii=False)

        for secret in (
                'EMBYSECRET', 'PLEXSECRET', 'APISECRET', 'AUTHSECRET',
                'COOKIESECRET', 'SESSIONSECRET', 'TOKENSECRET'):
            self.assertNotIn(secret, encoded)
        for sensitive_key in ('media_path', 'source_path', 'mpv_cmd', 'options',
                              'api_key', 'headers', 'play_session_id'):
            self.assertNotIn(sensitive_key, encoded)
        self.assertIn('Episode 1', encoded)
        self.assertIn('Keep this title', encoded)
        self.assertIn('"order": 3', encoded)


class MpvChapterPlaybackTests(unittest.TestCase):
    def test_start_entry_registers_cmd_path_and_injects_loaded_first_item(self):
        startup = 'http://127.0.0.1:58000/cd2/startup'
        mpv = _FakeMpv(startup)
        command = ['mpv', startup]
        data = {
            'media_path': startup,
            'chapters': [{'title': 'Opening', 'time': 0.0},
                         {'title': 'Main', 'time': 100.5}],
            'use_strm_cd2_url': True,
            'sub_inner_idx': 0,
        }
        with mock.patch.object(players.subprocess, 'Popen') as popen, \
                mock.patch.object(players, 'activate_window_by_pid'), \
                mock.patch.object(players, 'init_player_instance', return_value=mpv), \
                mock.patch.object(players.configs, 'fullscreen', False), \
                mock.patch.object(players.configs, 'player_proxy', ''):
            players.mpv_player_start(
                cmd=command, media_title='Episode', mount_disk_mode=False,
                data=data, get_stop_sec=False,
            )

        self.assertEqual(popen.call_args.args[0][1], startup)
        self.assertEqual(mpv._etlp_startup_media_path, startup)
        self.assertEqual(mpv.set_chapters, [[
            {'title': 'Opening', 'time': 0.0},
            {'title': 'Main', 'time': 100.5},
        ]])
        self.assertEqual(len(mpv.callbacks['file-loaded']), 1)

    def test_refreshed_current_item_chapters_are_applied_to_original_gateway(self):
        startup = 'http://127.0.0.1:58000/cd2/startup'
        refreshed = 'http://127.0.0.1:58000/cd2/refreshed'
        mpv = _FakeMpv(startup)
        data = {
            'basename': 'ep-1.mkv', 'media_path': startup,
            'item_id': 'ep-1', 'mount_disk_mode': False,
            'media_title': 'Episode 1', 'chapters': [], 'sub_file': None,
        }
        episodes = [{
            'basename': 'ep-1.mkv', 'media_path': refreshed,
            'item_id': 'ep-1', 'media_title': 'Episode 1', 'sub_file': None,
            'chapters': [{'title': 'Opening', 'time': 0.0},
                         {'title': 'Credits', 'time': 321.75}],
        }]
        with mock.patch.object(players, 'list_episodes', return_value=episodes), \
                mock.patch.object(players.configs.raw, 'getboolean', return_value=False):
            players.playlist_add_mpv(mpv, data, limit=1)
            self.assertTrue(mpv.chapter_event.wait(1))

        self.assertEqual(mpv.set_chapters, [[
            {'title': 'Opening', 'time': 0.0},
            {'title': 'Credits', 'time': 321.75},
        ]])
        self.assertIn(players._mpv_path_key(startup), mpv._etlp_chapters_by_path)
        self.assertIn(players._mpv_path_key(refreshed), mpv._etlp_chapters_by_path)

        # The actual startup command can instead point to a mounted file.
        # The later parser response still contains only the gateway URLs.
        mpv = _FakeMpv(os.path.abspath('cache/ep-1.mkv'))
        mpv._etlp_startup_media_path = mpv.path
        with mock.patch.object(players, 'list_episodes', return_value=episodes), \
                mock.patch.object(players.configs.raw, 'getboolean', return_value=False):
            players.playlist_add_mpv(mpv, data, limit=1)
            self.assertTrue(mpv.chapter_event.wait(1))
        self.assertEqual(mpv.native_chapters, episodes[0]['chapters'])

    def test_same_basename_and_title_use_selected_source_and_unique_mpv_titles(self):
        episodes = [
            dict(basename='movie.mkv', media_path=f'/{i}/movie.mkv',
                 item_id=str(i), media_source_id=f's{i}', media_title='movie.mkv',
                 mount_disk_mode=True, chapters=[], sub_file=None)
            for i in range(3)
        ]
        original = [item.copy() for item in episodes]
        current = episodes[1].copy()
        mpv = _PlaylistFakeMpv(current['media_path'])
        playlist = players.playlist_add_mpv(mpv, current, eps_data=episodes)
        self.assertTrue(mpv.playlist_done.wait(2))
        self.assertEqual([ep['item_id'] for ep in playlist.values() if ep.get('is_start_file')], ['1'])
        self.assertEqual([playlist[key]['item_id'] for key in mpv.mpv_playlist_titles], ['0', '1', '2'])
        self.assertEqual(mpv.mpv_playlist_titles[1], 'movie.mkv')
        self.assertEqual({args[0] for args in mpv.load_calls}, {'/0/movie.mkv', '/2/movie.mkv'})
        self.assertEqual([ep['media_title'] for ep in episodes],
                         [ep['media_title'] for ep in original])

    def test_mismatched_source_in_playlist_keeps_startup_as_single_item(self):
        data = dict(basename='same.mkv', media_path='A', item_id='one',
                    media_source_id='src-a', media_title='A', mount_disk_mode=True,
                    chapters=[], sub_file=None)
        mpv = _PlaylistFakeMpv('A')
        playlist = players.playlist_add_mpv(mpv, data, eps_data=[
            dict(data, media_source_id='src-b', media_path='B', media_title='B')])
        self.assertTrue(mpv.playlist_done.wait(1))
        self.assertEqual(mpv.mpv_playlist_titles, ['A'])
        self.assertEqual(list(playlist), ['A'])
        self.assertEqual(playlist['A']['media_source_id'], 'src-a')
        self.assertEqual(mpv.load_calls, [])

    def test_explicit_intro_offset_respects_resume_native_chapters_and_episode_identity(self):
        mpv = _FakeMpv('first')
        seeks = []
        original = mpv.command

        def command(name, *args):
            if name == 'seek':
                seeks.append(args)
            if name == 'get_property' and args == ('duration',):
                return 1800
            if name == 'get_property' and args == ('time-pos',):
                return 0.1
            return original(name, *args)

        mpv.command = command
        data = dict(netloc='emby.example', user_id='u', SeriesId='show', SeasonId='s1')
        with mock.patch.dict(players._intro_offsets, {}, clear=True):
            players._ensure_mpv_chapter_listener(mpv)
            players._register_mpv_chapter_data(mpv, data, 'first')
            message = mpv.callbacks['client-message'][0]
            for value in ('NaN', '-1', '1800', 'invalid'):
                message({'args': ['intro-start-sec', value]})
            self.assertFalse(players._intro_offsets)
            message({'args': ['intro-start-sec', '75.5']})
            for changes in ({'user_id': 'other'}, {'netloc': 'other'}, {'SeasonId': 's2'},
                            {'SeriesId': 'other'}, {'start_sec': 123}, {'SeriesId': None}):
                players._register_mpv_chapter_data(mpv, dict(data, **changes), 'next')
                mpv.path = 'next'
                mpv.callbacks['file-loaded'][0]({})
            players._register_mpv_chapter_data(mpv, data, 'next')
            mpv.native_chapters = [{'time': 0, 'title': 'Opening'}]
            mpv.callbacks['file-loaded'][0]({})
            self.assertFalse(seeks)
            mpv.native_chapters = []
            mpv.callbacks['file-loaded'][0]({})
            self.assertEqual(seeks, [(75.5, 'absolute')])
            message({'args': ['intro-start-sec', '0']})
            self.assertFalse(players._intro_offsets)

    def test_position_zero_during_prepend_is_not_reported_for_previous_episode(self):
        mpv = _PlaylistFakeMpv('current')
        rows = [
            dict(media_title=title, item_id=title, basename='same.mkv', media_path=title,
                 mount_disk_mode=True, chapters=[], sub_file=None)
            for title in ('previous', 'current', 'next')
        ]
        ready = threading.Event()
        sampled = threading.Event()
        original = mpv.command

        def command(command, *args):
            if command == 'get_property':
                if args == ('media-title',):
                    return 'current'
                if args == ('time-pos',):
                    return 22
                if args == ('playlist-current-pos',):
                    sampled.set()
                    return 0
            return original(command, *args)

        mpv.command = command
        with mock.patch.object(players, '_wait_for_mpv_playback_start', side_effect=lambda _: ready.wait(3)), \
                mock.patch.object(players.time, 'sleep', side_effect=OSError('stop sampling')):
            players.playlist_add_mpv(mpv, rows[1], eps_data=rows)
            try:
                times, _ = players.stop_sec_mpv(mpv, stop_sec_only=False)
                self.assertEqual(times, {'current': 22})
                self.assertTrue(sampled.is_set())
                self.assertEqual(mpv.mpv_stop_sec_by_pos, {})
            finally:
                ready.set()
                self.assertTrue(mpv.playlist_done.wait(2))
        self.assertEqual(mpv.mpv_playlist_titles, ['previous', 'current', 'next'])
        with mock.patch.object(players.time, 'sleep', side_effect=OSError('stop sampling')):
            players.stop_sec_mpv(mpv, stop_sec_only=False)
        self.assertEqual(mpv.mpv_stop_sec_by_pos, {0: 22})

    def test_playlist_waits_for_playback_progress_before_adding(self):
        startup = 'http://127.0.0.1:58000/cd2/startup'
        next_gateway = 'http://127.0.0.1:58000/cd2/next'
        mpv = _PlaylistFakeMpv(startup)
        mpv.auto_advance_time_pos = False
        data = {
            'basename': 'ep-1.mkv', 'media_path': startup,
            'item_id': 'ep-1', 'mount_disk_mode': False,
            'media_title': 'Episode 1', 'chapters': [], 'sub_file': None,
        }
        episodes = [
            dict(data),
            {
                'basename': 'ep-2.mkv', 'media_path': next_gateway,
                'item_id': 'ep-2', 'media_title': 'Episode 2',
                'chapters': [], 'sub_file': None,
            },
        ]
        with mock.patch.object(players.configs.raw, 'getboolean', return_value=False):
            players.playlist_add_mpv(mpv, data, eps_data=episodes, limit=2)
            self.assertTrue(mpv.time_pos_read_event.wait(1))
            self.assertFalse(mpv.load_event.wait(0.1))
            mpv.time_pos = 0.5
            self.assertTrue(mpv.load_event.wait(1))
            self.assertTrue(mpv.playlist_done.wait(1))

    def test_playlist_start_timeout_skips_addition_and_done_message(self):
        startup = 'http://127.0.0.1:58000/cd2/startup'
        next_gateway = 'http://127.0.0.1:58000/cd2/next'
        mpv = _PlaylistFakeMpv(startup)
        mpv.auto_advance_time_pos = False
        data = {
            'basename': 'ep-1.mkv', 'media_path': startup,
            'item_id': 'ep-1', 'mount_disk_mode': False,
            'media_title': 'Episode 1', 'chapters': [], 'sub_file': None,
        }
        episodes = [
            dict(data),
            {
                'basename': 'ep-2.mkv', 'media_path': next_gateway,
                'item_id': 'ep-2', 'media_title': 'Episode 2',
                'chapters': [], 'sub_file': None,
            },
        ]
        with mock.patch.object(players.configs.raw, 'getboolean', return_value=False), \
                mock.patch.object(players, '_MPV_PLAYLIST_START_TIMEOUT_SECONDS', 0.05), \
                mock.patch.object(players, '_MPV_PLAYLIST_START_POLL_SECONDS', 0.01):
            players.playlist_add_mpv(mpv, data, eps_data=episodes, limit=2)
            self.assertTrue(mpv.time_pos_read_event.wait(1))
            self.assertFalse(mpv.load_event.wait(0.2))
            self.assertFalse(mpv.playlist_done.is_set())

    def test_playlist_ipc_close_skips_addition_and_done_message(self):
        startup = 'http://127.0.0.1:58000/cd2/startup'
        next_gateway = 'http://127.0.0.1:58000/cd2/next'
        mpv = _PlaylistFakeMpv(startup)
        mpv.time_pos_error = players.MPVError('closed')
        data = {
            'basename': 'ep-1.mkv', 'media_path': startup,
            'item_id': 'ep-1', 'mount_disk_mode': False,
            'media_title': 'Episode 1', 'chapters': [], 'sub_file': None,
        }
        episodes = [
            dict(data),
            {
                'basename': 'ep-2.mkv', 'media_path': next_gateway,
                'item_id': 'ep-2', 'media_title': 'Episode 2',
                'chapters': [], 'sub_file': None,
            },
        ]
        with mock.patch.object(players.configs.raw, 'getboolean', return_value=False):
            players.playlist_add_mpv(mpv, data, eps_data=episodes, limit=2)
            self.assertTrue(mpv.time_pos_read_event.wait(1))
            self.assertFalse(mpv.load_event.wait(0.2))
            self.assertFalse(mpv.playlist_done.is_set())

    def test_playlist_uses_gateway_even_with_old_cache_flags_for_old_and_new_loadfile(self):
        for supports_index in (False, True):
            with self.subTest(supports_index=supports_index):
                startup = 'http://127.0.0.1:58000/cd2/startup'
                next_gateway = 'http://127.0.0.1:58000/cd2/next'
                mpv = _PlaylistFakeMpv(startup, supports_index=supports_index)
                data = {
                    'basename': 'ep-1.mkv', 'media_path': startup,
                    'item_id': 'ep-1', 'mount_disk_mode': False,
                    'media_title': 'Episode 1',
                    'chapters': [{'title': 'Opening', 'time': 0.0}],
                    'gui_without_confirm': True,
                    'sub_file': None,
                }
                episodes = [
                    dict(data),
                    {
                        'basename': 'ep-2.mkv', 'media_path': next_gateway,
                        'item_id': 'ep-2', 'fake_name': 'ep-2.mkv',
                        'media_title': 'Episode 2', 'sub_file': None,
                        'sub_inner_idx': 0,
                        'chapters': [{'title': 'Credits', 'time': 222.25}],
                        'source_path': next_gateway,
                    },
                ]
                with mock.patch.object(players.configs.raw, 'getboolean', return_value=False):
                    players.playlist_add_mpv(mpv, data, eps_data=episodes, limit=2)
                    self.assertTrue(mpv.load_event.wait(1))
                    self.assertEqual(len(mpv.load_calls), 1)
                    self.assertEqual(mpv.load_calls[0][0], next_gateway)
                    self.assertEqual(len(mpv.load_calls[0]), 4 if supports_index else 3)
                    self.assertEqual(mpv.load_calls[0][1], 'append')
                    self.assertNotIn('chapters-file', mpv.load_calls[0][-1])
                    self.assertTrue(mpv.playlist_done.wait(1))

                mpv.path = next_gateway
                mpv.native_chapters = []
                mpv.callbacks['file-loaded'][0]({})
                self.assertEqual(mpv.set_chapters[-1], [
                    {'title': 'Credits', 'time': 222.25},
                ])

    def test_file_loaded_uses_actual_path_and_preserves_native_chapters(self):
        startup = os.path.join('relative', 'episode-1.mkv')
        mpv = _FakeMpv(os.path.abspath(startup))
        players._register_mpv_chapter_data(
            mpv,
            {'item_id': 'ep-1', 'media_path': startup,
             'chapters': [{'title': 'Opening', 'time': 0.0},
                          {'title': 'Credits', 'time': 100.5}]},
        )
        players._ensure_mpv_chapter_listener(mpv)
        players._ensure_mpv_chapter_listener(mpv)
        self.assertEqual(len(mpv.callbacks['file-loaded']), 1)

        embedded = [{'title': 'Embedded chapter', 'time': 12.0}]
        mpv.native_chapters = embedded
        mpv.callbacks['file-loaded'][0]({})
        self.assertEqual(mpv.native_chapters, embedded)
        self.assertEqual(mpv.set_chapters, [])

        mpv.native_chapters = []
        mpv.callbacks['file-loaded'][0]({})
        self.assertEqual(mpv.set_chapters, [[
            {'title': 'Opening', 'time': 0.0},
            {'title': 'Credits', 'time': 100.5},
        ]])

        mpv.callbacks['file-loaded'][0]({})
        self.assertEqual(len(mpv.set_chapters), 1)

    def test_inserted_and_appended_cd2_episodes_keep_their_own_chapters(self):
        def episode(number):
            return {
                'item_id': f'ep-{number}', 'basename': f'ep-{number}.strm',
                'media_path': f'http://127.0.0.1:58000/cd2/episode-{number}',
                'media_title': f'Episode {number}', 'sub_file': None,
                'mount_disk_mode': True,
                'chapters': [{'title': f'Chapter {number}', 'time': number + 0.25}],
            }

        episodes = [episode(number) for number in (1, 2, 3)]
        current = episodes[1]
        mpv = _PlaylistFakeMpv(current['media_path'])
        with mock.patch.object(players.configs.raw, 'getboolean', return_value=False):
            players.playlist_add_mpv(mpv, current, eps_data=episodes, limit=2)
            self.assertTrue(mpv.playlist_done.wait(1))

        calls = {args[0]: args for args in mpv.load_calls}
        self.assertEqual(set(calls), {episodes[0]['media_path'], episodes[2]['media_path']})
        self.assertEqual(calls[episodes[0]['media_path']][1:3], ('insert-at', '0'))
        self.assertEqual(calls[episodes[2]['media_path']][1:3], ('append', '-1'))
        for ep in (episodes[2], episodes[0], current):
            mpv.path = ep['media_path']
            mpv.native_chapters = []
            mpv.callbacks['file-loaded'][0]({})
            self.assertEqual(mpv.native_chapters, ep['chapters'])

    def test_gateway_paths_are_isolated_and_legacy_intro_is_supported(self):
        first = 'http://127.0.0.1:58000/cd2/nonce-a'
        second = 'http://127.0.0.1:58000/cd2/nonce-b'
        mpv = _FakeMpv(first)
        players._register_mpv_chapter_data(
            mpv,
            {'item_id': 'ep-1', 'media_path': first,
             'intro_start': 0.0, 'intro_end': 42.25},
        )
        players._register_mpv_chapter_data(
            mpv,
            {'item_id': 'ep-2', 'media_path': second, 'chapters': []},
        )
        players._ensure_mpv_chapter_listener(mpv)
        mpv.callbacks['file-loaded'][0]({})
        self.assertEqual(mpv.set_chapters, [[
            {'title': 'Opening', 'time': 0.0},
            {'title': 'Main', 'time': 42.25},
        ]])

        mpv.path = second
        mpv.native_chapters = []
        mpv.callbacks['file-loaded'][0]({})
        self.assertEqual(len(mpv.set_chapters), 1)

        mpv.path = 'http://127.0.0.1:58000/cd2/unknown'
        mpv.callbacks['file-loaded'][0]({})
        self.assertEqual(len(mpv.set_chapters), 1)

        mpv.path = first
        mpv.native_chapters = []
        mpv.callbacks['file-loaded'][0]({})
        self.assertEqual(mpv.set_chapters[-1], [
            {'title': 'Opening', 'time': 0.0},
            {'title': 'Main', 'time': 42.25},
        ])

    def test_path_change_between_reads_skips_stale_injection(self):
        first = 'http://127.0.0.1:58000/cd2/nonce-a'
        second = 'http://127.0.0.1:58000/cd2/nonce-b'
        mpv = _FakeMpv(first)
        players._register_mpv_chapter_data(
            mpv,
            {'item_id': 'ep-1', 'media_path': first,
             'chapters': [{'title': 'Opening', 'time': 0.0}]},
        )
        players._ensure_mpv_chapter_listener(mpv)
        original_command = mpv.command
        path_reads = 0

        def changing_command(command, *args):
            nonlocal path_reads
            if command == 'get_property' and args == ('path',):
                path_reads += 1
                if path_reads == 2:
                    mpv.path = second
            return original_command(command, *args)

        mpv.command = changing_command
        mpv.callbacks['file-loaded'][0]({})
        self.assertEqual(mpv.set_chapters, [])


if __name__ == '__main__':
    unittest.main()
