import io
import threading
import unittest
import urllib.error
from configparser import ConfigParser
from contextlib import nullcontext
from types import SimpleNamespace
from unittest import mock

from tests.test_players import _FakeMpv
from utils import data_parser, net_tools, player_manager, players


ORIGIN = 'https://origin.test/video/episode one.mkv?session=PRIVATE'
REDIRECT = 'https://cdn.test/live.mkv?signature=SIGNED'
PREFIX = 'https://relay.test/proxy?url='


def parse_playback(*, resolved=REDIRECT, enabled=True, prefix=False, direct=False):
    source = dict(Id='s1', ItemId='1', Path='/media/episode.mkv', Container='mkv',
                  MediaStreams=[], RunTimeTicks=3600 * 10**7)
    if direct:
        source.update(Path='https://strm.test/episode.mkv', Container='strm')
    received = {
        'extraData': {'mainEpInfo': {'Id': '1', 'Type': 'Movie', 'Path': source['Path']}},
        'ApiClient': {'_serverAddress': 'https://origin.test', '_serverVersion': '4.10.0.40'},
        'playbackUrl': ('https://origin.test/emby/Items/1/stream.mkv?X-Emby-Token=PRIVATE'
                        '&X-Emby-Device-Id=device&MediaSourceId=s1&StartTimeTicks=0&UserId=user'),
        'request': {'headers': {}},
        'playbackData': {'PlaySessionId': 'session', 'MediaSources': [source]},
        'mountDiskEnable': 'false',
    }

    def match(host, section, key, **kwargs):
        return {'redirect_check_host': enabled, 'stream_prefix': prefix, 'strm_direct_host': direct}.get(key, False)

    with mock.patch.object(data_parser, 'show_version_info'), \
            mock.patch.object(data_parser, 'main_ep_to_title', return_value='Episode'), \
            mock.patch.object(data_parser, 'main_ep_intro_time', return_value={}), \
            mock.patch.object(data_parser, 'logger_setup'), \
            mock.patch.object(data_parser, 'logger') as log, \
            mock.patch.object(data_parser, 'match_version_range', return_value=True), \
            mock.patch.object(data_parser, 'force_disk_mode_by_path', return_value=False), \
            mock.patch.object(data_parser.configs, 'media_title_translate', return_value={}), \
            mock.patch.object(data_parser.configs, 'check_str_match', side_effect=match), \
            mock.patch.object(data_parser.configs, 'ini_str_split', return_value=[PREFIX]), \
            mock.patch.object(data_parser.configs, 'string_replace_by_ini_pair', side_effect=lambda url, *_: url), \
            mock.patch.object(data_parser, 'get_redirect_url', side_effect=lambda url: resolved or url) as lookup:
        data = data_parser.parse_received_data_emby(received)
    return data, lookup, log


class RedirectLookupTests(unittest.TestCase):
    def setUp(self):
        cache = mock.patch.dict(net_tools.redirect_url_cache, clear=True)
        cache.start()
        self.addCleanup(cache.stop)
        opener = mock.patch.object(net_tools.urllib.request, 'build_opener')
        self.open = opener.start().return_value.open
        self.addCleanup(opener.stop)

    def cache_rules(self, rules=''):
        raw = ConfigParser()
        raw.read_dict({'dev': {'redirect_expire_minute': rules}})
        config = mock.patch.object(net_tools.configs, 'raw', raw)
        config.start()
        self.addCleanup(config.stop)
        timer = mock.patch.object(net_tools, 'time')
        self.clock = timer.start()
        self.addCleanup(timer.stop)
        self.now = 0.
        self.clock.monotonic.side_effect = lambda: self.now
        self.clock.time.side_effect = lambda: 10000 - self.now
        handler = mock.patch.object(net_tools.urllib.request, 'HTTPSHandler')
        handler.start()
        self.addCleanup(handler.stop)
        self.open.side_effect = lambda *a, **k: nullcontext(
            SimpleNamespace(url=f'https://cdn.test/{self.open.call_count}'))

    def test_cache_excludes_only_the_session_query_key(self):
        self.cache_rules()
        url = 'https://origin.test/videos/1?api_key=PRIVATE&PlaySessionId=a&variant=720'
        first = net_tools.get_redirect_url(url)
        self.assertEqual(first, net_tools.get_redirect_url(url.replace('Id=a', 'Id=b')))
        self.assertEqual(first, net_tools.get_redirect_url(url.replace('PlaySessionId=a&', '')))
        self.assertEqual(1, self.open.call_count)
        for changed in (url.replace('720', '1080'), url.replace('PRIVATE', 'other'),
                        url.replace('Id=a', 'IdExtra=a'), url + '&flag=', url + '&variant=720'):
            self.assertNotEqual(first, net_tools.get_redirect_url(changed))
        self.assertNotIn('PRIVATE', repr(list(net_tools.redirect_url_cache)))

    def test_cache_preserves_path_value_and_query_encoding_and_separates_follow_mode(self):
        self.cache_rules()
        url = 'https://origin.test/PlaySessionId/one?note=PlaySessionId&item=a%20b'
        first = net_tools.get_redirect_url(url)
        for changed in (url.replace('/one', '/two'), url.replace('=PlaySessionId', '=another'),
                        url.replace('%20', '+')):
            self.assertNotEqual(first, net_tools.get_redirect_url(changed))
        followed = net_tools.get_redirect_url(url, follow_redirect=True)
        self.assertNotEqual(first, followed)
        self.assertEqual(followed, net_tools.get_redirect_url(url, follow_redirect=True))
        self.assertEqual(first, net_tools.get_redirect_url(url))

    def test_expiry_runs_from_lookup_success_and_is_checked_before_reuse(self):
        self.cache_rules('ORIGIN.test:1')
        resolve = self.open.side_effect

        def delayed(*args, **kwargs):
            self.now += 10
            return resolve(*args, **kwargs)

        self.open.side_effect = delayed
        first = net_tools.get_redirect_url(ORIGIN)
        self.now = 69.999
        self.assertEqual(first, net_tools.get_redirect_url(ORIGIN))
        self.now = 70
        self.assertNotEqual(first, net_tools.get_redirect_url(ORIGIN))
        self.assertEqual(2, self.open.call_count)

    def test_expiry_keywords_match_authority_or_explicit_case_sensitive_path_only(self):
        self.cache_rules('video:1; /Library/Movies:1; https://EDGE.test:8096/Box:1; /edge:1; '
                         'bad; broken:x; :0; nope:-3')
        urls = ('https://VIDEO.test/1', 'https://origin.test/Library/Movies/1', 'https://edge.test:8096/Box/1',
                'https://origin.test/videos/1?token=video', 'https://origin.test/library/Movies/1',
                'https://edge.test:8096/box/1', 'https://edge.test/other')
        initial = [net_tools.get_redirect_url(url) for url in urls]
        self.now = 60
        for index, url in enumerate(urls):
            with self.subTest(url=url):
                self.assertEqual(index >= 3, initial[index] == net_tools.get_redirect_url(url))

    def test_zero_minute_rule_never_reuses_a_redirect(self):
        self.cache_rules('ignored；origin：0')
        self.assertNotEqual(net_tools.get_redirect_url(ORIGIN), net_tools.get_redirect_url(ORIGIN))
        self.assertEqual({}, net_tools.redirect_url_cache)

    def test_late_publication_cannot_shorten_a_fresher_lookup(self):
        self.cache_rules('origin:1')
        newer = []

        def interleave(*args):
            if self.now == 0:
                self.now = 10
                newer.append(net_tools.get_redirect_url(ORIGIN))

        with mock.patch.object(net_tools.logger, 'info', side_effect=interleave):
            net_tools.get_redirect_url(ORIGIN)
        self.now = 61
        self.assertEqual(newer[0], net_tools.get_redirect_url(ORIGIN))
        self.assertEqual(2, self.open.call_count)

    def test_capacity_prefers_expired_then_oldest_success(self):
        self.cache_rules('soon.test:1')
        first = net_tools.get_redirect_url(ORIGIN)
        net_tools.get_redirect_url('https://soon.test/temporary')
        for n in range(254):
            net_tools.get_redirect_url(f'https://stable.test/{n}')
        self.now = 60
        net_tools.get_redirect_url('https://stable.test/next')
        self.assertEqual(256, len(net_tools.redirect_url_cache))
        self.assertEqual(first, net_tools.get_redirect_url(ORIGIN))
        net_tools.get_redirect_url('https://stable.test/newer')
        self.assertNotEqual(first, net_tools.get_redirect_url(ORIGIN))
        self.assertEqual(256, len(net_tools.redirect_url_cache))

    def test_cleanup_can_run_during_lookup_without_removing_its_new_result(self):
        self.cache_rules('origin:1; malformed')
        initial = net_tools.get_redirect_url(ORIGIN)
        net_tools.get_redirect_url('https://origin.test/also-expired')
        self.now = 60
        started, finish, swept = threading.Event(), threading.Event(), threading.Event()
        resolve = self.open.side_effect

        def blocked(*args, **kwargs):
            started.set()
            finish.wait(3)
            return resolve(*args, **kwargs)

        def sweep():
            try:
                net_tools.check_redirect_cache_expired_loop()
            except StopIteration:
                swept.set()

        self.clock.sleep.side_effect = StopIteration
        self.open.side_effect = blocked
        results = []
        worker = threading.Thread(target=lambda: results.append(net_tools.get_redirect_url(ORIGIN)))
        cleaner = threading.Thread(target=sweep)
        worker.start()
        try:
            self.assertTrue(started.wait(1))
            cleaner.start()
            self.assertTrue(swept.wait(1))
            self.assertEqual({}, net_tools.redirect_url_cache)
        finally:
            finish.set()
            worker.join(3)
            if cleaner.ident is not None:
                cleaner.join(3)
        self.assertNotEqual(initial, results[0])
        self.assertEqual(results[0], net_tools.get_redirect_url(ORIGIN))
        self.assertEqual(3, self.open.call_count)

    def test_relative_redirect_resolves_from_requested_url_and_closes_response(self):
        body = io.BytesIO()
        self.open.side_effect = urllib.error.HTTPError(
            net_tools.safe_url(ORIGIN), 302, 'Found', {'Location': '../media.mkv?signature=SIGNED'}, body)
        expected = 'https://origin.test/media.mkv?signature=SIGNED'
        self.assertEqual(expected, net_tools.get_redirect_url(ORIGIN))
        self.assertTrue(body.closed)
        self.assertEqual(expected, net_tools.get_redirect_url(ORIGIN))
        self.open.assert_called_once()

    def test_encoded_path_without_redirect_is_not_cached(self):
        response = self.open.return_value
        response.url = net_tools.safe_url(ORIGIN)
        response.__enter__.return_value = response
        self.assertEqual(ORIGIN, net_tools.get_redirect_url(ORIGIN))
        self.assertEqual({}, net_tools.redirect_url_cache)
        self.assertTrue(response.close.called or response.__exit__.called)

    def test_failed_follow_does_not_cache_or_log_signed_destination(self):
        body = io.BytesIO()
        self.open.side_effect = urllib.error.HTTPError(REDIRECT, 403, 'SIGNED', {}, body)
        with mock.patch.object(net_tools, 'logger') as log:
            self.assertEqual(ORIGIN, net_tools.get_redirect_url(ORIGIN, follow_redirect=True))
        self.assertTrue(body.closed)
        self.assertEqual({}, net_tools.redirect_url_cache)
        self.assertNotIn('SIGNED', str(log.mock_calls))

    def test_redirect_to_non_http_location_is_not_a_media_target(self):
        body = io.BytesIO()
        self.open.side_effect = urllib.error.HTTPError(
            net_tools.safe_url(ORIGIN), 302, 'Found', {'Location': 'file:///tmp/movie.mkv'}, body)
        self.assertEqual(ORIGIN, net_tools.get_redirect_url(ORIGIN))
        self.assertTrue(body.closed)
        self.assertEqual({}, net_tools.redirect_url_cache)

    def test_successful_follow_closes_media_response_without_reading_it(self):
        response = self.open.return_value
        response.url = REDIRECT
        response.__enter__.return_value = response
        self.assertEqual(REDIRECT, net_tools.get_redirect_url(ORIGIN, follow_redirect=True))
        self.assertTrue(response.close.called or response.__exit__.called)
        response.read.assert_not_called()


class RedirectStartupTests(unittest.TestCase):
    def launch(self, data, path=None, exe='mpv.exe'):
        path = path or data['media_path']
        original = [exe, path]
        player = _FakeMpv(path)
        with mock.patch.object(players.subprocess, 'Popen') as popen, \
                mock.patch.object(players, 'activate_window_by_pid'), \
                mock.patch.object(players, 'init_player_instance', return_value=player), \
                mock.patch.object(players, 'logger') as log:
            players.mpv_player_start(original, data=data, media_title='Episode',
                                     mount_disk_mode=data['mount_disk_mode'], start_sec=15)
        self.assertEqual(path, original[1])
        self.assertEqual(path, player._etlp_startup_media_path)
        if data.get('chapters'):
            self.assertEqual(data['chapters'], player.native_chapters)
        return popen.call_args.args[0], log

    def test_redirect_matches_lookup_user_agent_only_inside_first_file(self):
        data, lookup, parse_log = parse_playback()
        lookup.assert_called_once()
        self.assertEqual(REDIRECT, data['media_path'])
        data['chapters'] = [{'title': 'First', 'time': 0}]
        args, log = self.launch(data)
        agent = net_tools.requests_urllib(ORIGIN, req_only=True).get_header('User-agent')
        self.assertEqual(['mpv.exe', '--{', '--user-agent=' + agent, REDIRECT, '--}'], args[:5])
        self.assertIn('--start=15', args[5:])
        self.assertIn('--force-media-title=Episode', args[5:])
        self.assertFalse(any(a.startswith('--user-agent=') for a in args[5:]))
        for marker in ('PRIVATE', 'SIGNED'):
            self.assertNotIn(marker, str(parse_log.mock_calls) + str(log.mock_calls))

    def test_non_redirected_and_unrelated_files_keep_their_normal_options(self):
        redirected, _, _ = parse_playback()
        plain, _, _ = parse_playback(resolved=None)
        disabled, lookup, _ = parse_playback(enabled=False)
        lookup.assert_not_called()
        wrapped, _, _ = parse_playback(prefix=True)
        self.assertEqual(PREFIX + REDIRECT, wrapped['media_path'])
        for data, path, exe in (
                (plain, None, 'mpv'), (disabled, None, 'mpv'), (wrapped, None, 'mpv'),
                (redirected, 'https://another.test/other.mkv', 'mpv'),
                (redirected, None, 'MPVNET.EXE'),
                (dict(redirected, use_strm_cd2_url=True), None, 'mpv'),
                (dict(redirected, mount_disk_mode=True), '/local/file.mkv', 'mpv')):
            with self.subTest(exe=exe, path=path):
                args, _ = self.launch(data, path=path, exe=exe)
                self.assertEqual(path or data['media_path'], args[1])
                self.assertNotIn('--{', args)
                self.assertFalse(any(a.startswith('--user-agent=') for a in args))


NEXT = 'https://origin.test/next.mkv'
RESOLVED_NEXT = 'https://cdn.test/next.mkv?signature=SIGNED'


class _Queue(_FakeMpv):
    def __init__(self, current, following):
        super().__init__(current)
        self.rows = [dict(id=1, filename=current, playing=True, current=True),
                     dict(id=2, filename=following), dict(id=3, filename='last.mkv')]
        self.mpv_playlist_titles = ['first', 'next', 'last']
        self._etlp_positions_ready = True
        self._etlp_startup_media_path = current
        self.writes = []
        self.ready_at_write = []
        self.after_write = None

    def command(self, name, *args):
        if (name, *args) == ('get_property', 'playlist'):
            return [row.copy() for row in self.rows]
        self.writes.append((name, *args))
        self.ready_at_write.append(self._etlp_positions_ready)
        if name == 'loadfile':
            index = int(args[2]) if args[1] == 'insert-at' else len(self.rows)
            self.rows.insert(index, dict(id=4, filename=args[0]))
        elif name == 'playlist-move':
            self.rows.insert(args[1], self.rows.pop(args[0]))
        elif name == 'playlist-remove':
            self.rows.pop(args[0])
        if self.after_write:
            self.after_write(name)


def queued_playback(*, modern=True, redirected=False, prefix=False):
    data, _, _ = parse_playback(resolved=REDIRECT if redirected else None, prefix=prefix)
    url = (PREFIX if prefix else '') + NEXT
    command = ['loadfile', url, 'append'] + (['-1'] if modern else []) + ['force-media-title="next",start=0']
    mpv = _Queue(data['media_path'], url)
    manager = player_manager.PrefetchManager.__new__(player_manager.PrefetchManager)
    manager.data = data
    manager.player_kwargs = {'mpv': mpv}
    manager.playing_feedback_stop_event = threading.Event()
    manager.playlist_time = {'first': 60}
    manager.playlist_data = {
        'first': dict(file_path=data['file_path'], media_path=data['media_path'], stream_url=data['stream_url'],
                      total_sec=100, is_start_file=True),
        'next': dict(file_path='next.mkv', media_path=url, stream_url=url, total_sec=100, item_id='next',
                     mpv_cmd=command, chapters=[{'title': 'Opening', 'time': 0}]),
        'last': dict(file_path='last.mkv', media_path='last.mkv', total_sec=100),
    }
    return manager, mpv, command


def run_redirect(manager, resolve=None, *, prefix=False, enabled=True):
    def match(host, section, key, **kwargs):
        return enabled and {'redirect_check_host': host == 'origin.test', 'stream_prefix': prefix}.get(key, False)

    stop = manager.playing_feedback_stop_event
    with mock.patch.object(stop, 'wait', side_effect=lambda _: stop.set()), \
            mock.patch.object(player_manager.configs, 'check_str_match', side_effect=match), \
            mock.patch.object(player_manager.configs, 'ini_str_split', return_value=[PREFIX]), \
            mock.patch.object(player_manager, 'get_redirect_url', side_effect=resolve,
                              return_value=RESOLVED_NEXT) as lookup:
        manager.redirect_next_ep_loop()
    return lookup


class RedirectQueueTests(unittest.TestCase):
    def test_direct_strm_uses_pre_lookup_host_as_the_rule_input(self):
        data, lookup, _ = parse_playback(direct=True)
        lookup.assert_called_once_with('https://strm.test/episode.mkv')
        self.assertEqual('strm.test', data['_redirect_check_host'])
        self.assertEqual(REDIRECT, data['media_path'])

    def test_redirected_first_file_keeps_original_host_rule(self):
        manager, mpv, _ = queued_playback(redirected=True)
        lookup = run_redirect(manager)
        lookup.assert_called_once_with(NEXT, follow_redirect=True)
        self.assertEqual(RESOLVED_NEXT, mpv.rows[1]['filename'])

    def test_new_and_old_loadfile_retarget_only_the_next_episode(self):
        agent = net_tools.requests_urllib(NEXT, req_only=True).get_header('User-agent')
        for modern in (True, False):
            with self.subTest(modern=modern):
                manager, mpv, command = queued_playback(modern=modern)
                original = command.copy()
                run_redirect(manager)
                self.assertEqual(original, command)
                load = ('loadfile', RESOLVED_NEXT, 'insert-at', '1') if modern else ('loadfile', RESOLVED_NEXT, 'append')
                self.assertEqual((*load, original[-1] + ',user-agent=' + agent), mpv.writes[0])
                self.assertEqual([1, 4, 3], [row['id'] for row in mpv.rows])
                self.assertEqual(['first', 'next', 'last'], mpv.mpv_playlist_titles)
                self.assertTrue(mpv._etlp_positions_ready)
                self.assertFalse(any(mpv.ready_at_write))
                self.assertEqual(RESOLVED_NEXT, manager.playlist_data['next']['redirect_url'])
                self.assertEqual([{'title': 'Opening', 'time': 0.0}],
                                 players._lookup_mpv_chapter_data(mpv, RESOLVED_NEXT))

    def test_unmodified_target_disabled_host_and_local_or_cd2_paths_do_not_touch_queue(self):
        for case in ('same', 'disabled', 'local', 'cd2', 'prepending'):
            with self.subTest(case=case):
                manager, mpv, cmd = queued_playback()
                if case == 'local':
                    manager.playlist_data['next']['media_path'] = 'local.mkv'
                if case == 'cd2':
                    manager.playlist_data['next']['use_strm_cd2_url'] = True
                if case == 'prepending':
                    mpv._etlp_positions_ready = False
                lookup = run_redirect(manager, lambda url, **_: url, enabled=case != 'disabled')
                self.assertEqual(int(case == 'same'), lookup.call_count)
                self.assertFalse(mpv.writes)
                self.assertEqual(NEXT, cmd[1])
                self.assertNotIn('redirect_url', manager.playlist_data['next'])

    def test_old_loadfile_without_entry_ids_preserves_preceding_items(self):
        manager, mpv, _ = queued_playback(modern=False)
        mpv.rows.insert(0, dict(filename='previous.mkv'))
        mpv.mpv_playlist_titles.insert(0, 'previous')
        for row in mpv.rows:
            row.pop('id', None)
        run_redirect(manager)
        self.assertEqual(['previous.mkv', manager.data['media_path'], RESOLVED_NEXT, 'last.mkv'],
                         [row['filename'] for row in mpv.rows])
        self.assertEqual([('playlist-move', 4, 2), ('playlist-remove', 3)], mpv.writes[1:])

    def test_mismatched_loadfile_receipt_cannot_authorize_removal(self):
        manager, mpv, _ = queued_playback()
        original = mpv.command

        def wrong_receipt(name, *args):
            result = original(name, *args)
            return {'playlist_entry_id': 99} if name == 'loadfile' else result

        mpv.command = wrong_receipt
        run_redirect(manager)
        self.assertEqual(['loadfile'], [op[0] for op in mpv.writes])
        self.assertNotIn('redirect_url', manager.playlist_data['next'])

    def test_wrapped_target_keeps_prefix_without_overriding_the_relays_agent(self):
        manager, mpv, cmd = queued_playback(prefix=True)
        lookup = run_redirect(manager, prefix=True)
        lookup.assert_called_once_with(NEXT, follow_redirect=True)
        self.assertEqual(PREFIX + RESOLVED_NEXT, mpv.rows[1]['filename'])
        self.assertEqual(PREFIX + NEXT, cmd[1])
        self.assertNotIn('user-agent=', mpv.writes[0][-1])

    def test_late_lookup_after_stop_reorder_replacement_or_transition_does_not_write(self):
        for change in ('stop', 'switch', 'transition', 'reorder', 'same-url-new-id', 'other-player',
                       'other-command', 'other-source', 'other-titles', 'prepending'):
            with self.subTest(change=change):
                manager, mpv, cmd = queued_playback()

                def delayed(*args, **kwargs):
                    if change == 'stop':
                        manager.playing_feedback_stop_event.set()
                    elif change in ('switch', 'transition'):
                        mpv.rows[0]['current'] = False
                        mpv.rows[1]['current'] = True
                        if change == 'switch':
                            mpv.rows[0]['playing'] = False
                            mpv.rows[1]['playing'] = True
                    elif change == 'reorder':
                        mpv.rows[1], mpv.rows[2] = mpv.rows[2], mpv.rows[1]
                    elif change == 'same-url-new-id':
                        mpv.rows[1]['id'] = 9
                    elif change == 'other-player':
                        manager.player_kwargs['mpv'] = None
                    elif change == 'other-command':
                        manager.playlist_data['next']['mpv_cmd'] = ['loadfile', 'different']
                    elif change == 'other-source':
                        manager.playlist_data['next']['media_source_id'] = 'changed'
                    elif change == 'other-titles':
                        mpv.mpv_playlist_titles[1] = 'other'
                    elif change == 'prepending':
                        mpv._etlp_positions_ready = False
                    return RESOLVED_NEXT

                run_redirect(manager, delayed).assert_called_once()
                self.assertFalse(mpv.writes)
                self.assertEqual(NEXT, cmd[1])
                self.assertNotIn('redirect_url', manager.playlist_data['next'])

    def test_changed_queue_after_insertion_never_removes_an_unverified_item(self):
        for modern, trigger in ((True, 'loadfile'), (False, 'loadfile'), (False, 'playlist-move')):
            with self.subTest(modern=modern, trigger=trigger):
                manager, mpv, _ = queued_playback(modern=modern)

                def mutate(name):
                    if name == trigger:
                        mpv.rows.insert(1, dict(id=7, filename='external'))

                mpv.after_write = mutate
                run_redirect(manager)
                self.assertNotIn('playlist-remove', [op[0] for op in mpv.writes])
                self.assertNotIn('redirect_url', manager.playlist_data['next'])
                self.assertFalse(mpv._etlp_positions_ready)

    def test_failed_insert_does_not_remove_original_or_disable_stable_positions(self):
        manager, mpv, _ = queued_playback()
        original = mpv.command

        def fail(name, *args):
            if name == 'loadfile':
                raise OSError('failed')
            return original(name, *args)

        mpv.command = fail
        run_redirect(manager)
        self.assertEqual([1, 2, 3], [row['id'] for row in mpv.rows])
        self.assertTrue(mpv._etlp_positions_ready)
        self.assertNotIn('redirect_url', manager.playlist_data['next'])

    def test_sample_spanning_a_queue_edit_is_credited_by_title_only(self):
        _, mpv, _ = queued_playback()

        def read(name, field):
            if field == 'playlist-current-pos':
                mpv._etlp_playlist_epoch = object()
                return 2
            return {'media-title': 'next', 'time-pos': 22, 'speed': 1}.get(field)

        mpv.command = read
        with mock.patch.object(players.time, 'sleep', side_effect=OSError('end playback')):
            observed, _ = players.stop_sec_mpv(mpv, stop_sec_only=False)
        self.assertEqual({'next': 22}, observed)
        self.assertEqual({}, mpv.mpv_stop_sec_by_pos)
