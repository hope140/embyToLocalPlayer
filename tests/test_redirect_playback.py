import io
import unittest
import urllib.error
from unittest import mock

from tests.test_players import _FakeMpv
from utils import data_parser, net_tools, players


ORIGIN = 'https://origin.test/video/episode one.mkv?session=PRIVATE'
REDIRECT = 'https://cdn.test/live.mkv?signature=SIGNED'
PREFIX = 'https://relay.test/proxy?url='


def parse_playback(*, resolved=REDIRECT, enabled=True, prefix=False):
    source = dict(Id='s1', ItemId='1', Path='/media/episode.mkv', Container='mkv',
                  MediaStreams=[], RunTimeTicks=3600 * 10**7)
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
        return {'redirect_check_host': enabled, 'stream_prefix': prefix}.get(key, False)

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
