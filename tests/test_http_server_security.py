import json
import threading
import unittest
import urllib.error
import urllib.request
from configparser import ConfigParser
from http.client import HTTPMessage
from types import SimpleNamespace
from unittest import mock

import utils.http_server as http_server
import utils.players as players
import utils.net_tools as net_tools
import utils.tools as tools


class HttpSecurityUnitTests(unittest.TestCase):
    def test_local_request_wrapper_adds_protocol_header(self):
        for host in ('127.0.0.1', 'localhost', '[::1]'):
            with self.subTest(host=host):
                request = net_tools.requests_urllib(
                    f'http://{host}:58000/embyToLocalPlayer', _json={}, req_only=True)
                self.assertEqual(request.get_header('X-etlp-protocol'), '1')

    def test_non_loopback_bind_requires_strong_token_even_when_configured_local(self):
        for token in ('', 'short'):
            with self.subTest(token=token):
                raw = ConfigParser()
                raw.read_dict({'dev': {'listen_on_localhost': 'yes', 'http_server_token': token}})
                with mock.patch.object(http_server.configs, 'raw', raw), \
                        mock.patch.object(http_server, 'ThreadingHTTPServer') as server_cls:
                    with self.assertRaises(ValueError):
                        http_server.run_server(ip='0.0.0.0', port=0)
                server_cls.assert_not_called()

    def test_cd2_non_loopback_auth_allows_same_host_player_but_gates_remote_client(self):
        raw = ConfigParser()
        token = 't' * 32
        raw.read_dict({'dev': {'http_server_token': token}})

        def route(client_ip, authorization=None):
            handler = object.__new__(http_server.UserScriptRequestHandler)
            handler.command = 'GET'
            handler.path = '/cd2/opaque'
            handler.client_address = (client_ip, 12345)
            handler.server = SimpleNamespace(server_address=('192.0.2.10', 58000))
            handler.headers = {}
            if authorization is not None:
                handler.headers['Authorization'] = authorization
            handler.send_cd2_file = mock.Mock()
            handler._send_error = mock.Mock()
            return handler

        with mock.patch.object(http_server.configs, 'raw', raw):
            local_player = route('192.0.2.10')
            http_server.UserScriptRequestHandler.do_GET(local_player)
            local_player.send_cd2_file.assert_called_once_with()
            local_player._send_error.assert_not_called()

            for authorization in (None, 'Bearer wrong'):
                with self.subTest(authorization=authorization):
                    remote = route('192.0.2.11', authorization)
                    http_server.UserScriptRequestHandler.do_GET(remote)
                    remote.send_cd2_file.assert_not_called()
                    remote._send_error.assert_called_once()

            remote = route('192.0.2.11', f'Bearer {token}')
            http_server.UserScriptRequestHandler.do_GET(remote)
            remote.send_cd2_file.assert_called_once_with()

    def test_cd2_head_uses_the_same_authorization_boundary(self):
        raw = ConfigParser()
        token = 't' * 32
        raw.read_dict({'dev': {'http_server_token': token}})
        handler = object.__new__(http_server.UserScriptRequestHandler)
        handler.command = 'HEAD'
        handler.path = '/cd2/opaque'
        handler.client_address = ('192.0.2.11', 12345)
        handler.server = SimpleNamespace(server_address=('192.0.2.10', 58000))
        handler.headers = {'Authorization': f'Bearer {token}'}
        handler.send_cd2_file = mock.Mock()
        handler._send_error = mock.Mock()
        with mock.patch.object(http_server.configs, 'raw', raw):
            http_server.UserScriptRequestHandler.do_HEAD(handler)
        handler.send_cd2_file.assert_called_once_with()
        handler._send_error.assert_not_called()

    def test_explicit_localhost_bind_does_not_require_token(self):
        raw = ConfigParser()
        raw.read_dict({'dev': {'listen_on_localhost': 'yes', 'http_server_token': ''}})
        with mock.patch.object(http_server.configs, 'raw', raw), \
                mock.patch.object(http_server, 'ThreadingHTTPServer') as server_cls, \
                mock.patch.object(http_server, 'configure_gateway'):
            server_cls.return_value.server_address = ('localhost', 0)
            http_server.run_server(ip='localhost', port=0)
        server_cls.assert_called_once()
        server_cls.return_value.serve_forever.assert_called_once()
        server_cls.return_value.server_close.assert_called_once_with()

    def test_open_local_folder_uses_argument_vector(self):
        raw_platform = tools.configs.platform
        try:
            tools.configs.platform = 'Windows'
            with mock.patch.object(tools, 'translate_path_by_ini', return_value=r'C:\Media\evil & file.mkv'), \
                    mock.patch.object(tools.subprocess, 'Popen') as popen, \
                    mock.patch.object(tools, '_logger') as logger:
                tools.open_local_folder({'full_path': r'C:\Media\evil & file.mkv'})
            popen.assert_called_once_with(['explorer.exe', '/select,', r'C:\Media\evil & file.mkv'])
            logger.info.assert_called_once_with('open local folder')
        finally:
            tools.configs.platform = raw_platform


class EarlyPostResponseTests(unittest.TestCase):
    def make_post(self, path='/gui', *, ip='127.0.0.1', length='53', timeout=None):
        handler = object.__new__(http_server.UserScriptRequestHandler)
        handler.command = 'POST'
        handler.path = path
        handler.client_address = (ip, 12345)
        handler.headers = HTTPMessage()
        if length is not None:
            handler.headers['Content-Length'] = length
        io = mock.Mock()
        handler.send_response = io.status
        handler.send_header = io.header
        handler.end_headers = io.end_headers
        handler.wfile = io.output
        handler.rfile = io.input
        handler.connection = io.connection
        handler.connection.gettimeout.return_value = timeout
        handler._dispatch_post = mock.Mock(return_value=None)
        return handler, io

    def test_early_local_errors_write_and_flush_before_one_bounded_discard(self):
        for path, protocol, code, reason in (
                ('/gui', False, 404, 'route not found'),
                ('/shutdown', False, 403, 'X-ETLP-Protocol: 1 is required'),
                ('/openFolder', True, 400, 'Content-Type must be application/json')):
            with self.subTest(path=path):
                handler, io = self.make_post(path)
                if protocol:
                    handler.headers['X-ETLP-Protocol'] = '1'
                handler.rfile.read1.return_value = b'partial'
                with mock.patch.object(http_server.json, 'loads') as parse:
                    handler.do_POST()
                    handler.do_POST()
                io.status.assert_called_once_with(code)
                io.output.write.assert_called_once_with(json.dumps({'error': reason}).encode())
                io.input.read1.assert_called_once_with(53)
                io.input.read.assert_not_called()
                self.assertEqual([mock.call(.05), mock.call(None)], io.connection.settimeout.call_args_list)
                events = [call[0] for call in io.mock_calls]
                self.assertLess(events.index('output.write'), events.index('output.flush'))
                self.assertLess(events.index('output.flush'), events.index('input.read1'))
                parse.assert_not_called()
                handler._dispatch_post.assert_not_called()

    def test_discard_timeout_restores_existing_shorter_socket_deadline(self):
        handler, io = self.make_post(ip='::1', length='8192', timeout=.01)
        io.input.read1.side_effect = TimeoutError()
        handler.do_POST()
        io.status.assert_called_once_with(404)
        io.input.read1.assert_called_once_with(8192)
        self.assertEqual([mock.call(.01), mock.call(.01)], io.connection.settimeout.call_args_list)

    def test_ambiguous_large_and_nonlocal_rejections_do_not_read_or_change_timeout(self):
        for ip, length, extra in (
                ('192.0.2.1', '53', None), ('127.0.0.1', '53', ('transfer-encoding', 'chunked')),
                ('127.0.0.1', '53', ('Expect', '100-continue')),
                ('127.0.0.1', '53', ('Content-Length', '53')),
                *(('127.0.0.1', n, None) for n in (None, '0', '-1', '+1', '1.5', 'a', '1, 1', '8193', '9' * 5000))):
            with self.subTest(ip=ip, length=str(length)[:10], extra=extra):
                handler, io = self.make_post(ip=ip, length=length)
                if extra:
                    handler.headers[extra[0]] = extra[1]
                handler.do_POST()
                io.status.assert_called_once_with(404)
                self.assertEqual([], io.input.mock_calls)
                self.assertEqual([], io.connection.mock_calls)

    def test_consumed_bodies_never_trigger_a_second_read(self):
        for body, code in ((b'{}', 200), (b'[]', 400), (b'{', 400)):
            with self.subTest(body=body), mock.patch.object(http_server.configs, 'update'):
                handler, io = self.make_post('/openFolder', length=str(len(body)))
                handler.headers['X-ETLP-Protocol'] = '1'
                handler.headers['Content-Type'] = 'application/json'
                io.input.read.return_value = body
                handler.do_POST()
                io.status.assert_called_once_with(code)
                io.input.read.assert_called_once_with(len(body))
                io.input.read1.assert_not_called()
                self.assertEqual([], io.connection.mock_calls)


class HttpServerRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http_server.ThreadingHTTPServer(('127.0.0.1', 0), http_server.UserScriptRequestHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f'http://127.0.0.1:{cls.server.server_address[1]}'

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def _post(self, path, body, *, headers=None):
        encoded = json.dumps(body).encode('utf-8')
        request = urllib.request.Request(
            self.base_url + path, data=encoded, method='POST',
            headers={'Content-Type': 'application/json', **(headers or {})})
        try:
            with urllib.request.urlopen(request, timeout=3) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    def test_old_post_without_protocol_is_rejected(self):
        status, _ = self._post('/openFolder', {'full_path': r'C:\Media\movie.mkv'})
        self.assertEqual(status, 403)

    def test_new_post_is_accepted_and_responds_once(self):
        with mock.patch.object(http_server, 'open_local_folder') as open_folder:
            status, body = self._post(
                '/openFolder/', {'full_path': r'C:\Media\movie.mkv'},
                headers={'X-ETLP-Protocol': '1'})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {'msg': 'default'})
        open_folder.assert_called_once()

    def test_content_type_and_exact_route_validation(self):
        encoded = b'{}'
        request = urllib.request.Request(
            self.base_url + '/openFolder', data=encoded, method='POST',
            headers={'Content-Type': 'text/plain', 'X-ETLP-Protocol': '1'})
        with self.assertRaises(urllib.error.HTTPError) as context:
            urllib.request.urlopen(request, timeout=3)
        self.assertEqual(context.exception.code, 400)

        status, _ = self._post('/openFolder.evil', {}, headers={'X-ETLP-Protocol': '1'})
        self.assertEqual(status, 404)

    def test_legacy_qbittorrent_play_routes_return_not_found(self):
        for path in ('/playMediaFile', '/playMediaFile/'):
            with self.subTest(path=path):
                status, body = self._post(path, {}, headers={'X-ETLP-Protocol': '1'})
                self.assertEqual(status, 404)
                self.assertEqual(json.loads(body), {'error': 'route not found'})

        for method in ('GET', 'HEAD'):
            with self.subTest(method=method):
                request = urllib.request.Request(
                    self.base_url + '/send_media_file.mkv', method=method)
                with self.assertRaises(urllib.error.HTTPError) as context:
                    urllib.request.urlopen(request, timeout=3)
                self.assertEqual(context.exception.code, 404)

    def test_emby_thread_uses_parsed_payload(self):
        handler = object.__new__(http_server.UserScriptRequestHandler)
        parsed = self._start_play_data()
        try:
            with mock.patch.object(http_server, 'resolve_mpv_executable', return_value='mpv.exe'), \
                    mock.patch.object(http_server, 'parse_received_data_emby', return_value=parsed), \
                    mock.patch.object(http_server.threading, 'Thread') as thread:
                handler._dispatch_post('/embyToLocalPlayer/', {'server': 'raw payload'})
                thread.assert_called_once()
                calls = [call for call in thread.call_args_list
                         if call.kwargs.get('target') is http_server.start_play]
                self.assertEqual(len(calls), 1)
                self.assertIs(calls[0].kwargs['args'][0], parsed)
                self.assertEqual(calls[0].kwargs['args'][2], 'mpv.exe')
        finally:
            lease = http_server._current_playback_lease
            if lease is not None:
                http_server._release_playback_lease(lease)

    def test_non_emby_route_is_never_dispatched(self):
        for suffix in ('', '/'):
            with mock.patch.object(http_server, '_start_playback_thread') as start:
                status, _ = self._post('/plexToLocalPlayer' + suffix, {},
                                       headers={'X-ETLP-Protocol': '1'})
                self.assertEqual(status, 404)
                start.assert_not_called()

    def test_missing_mpv_configuration_is_reported_and_releases_lease(self):
        with mock.patch.object(http_server, 'parse_received_data_emby', return_value=self._start_play_data()), \
                mock.patch.object(tools.shutil, 'which', return_value=None):
            status, body = self._post('/embyToLocalPlayer', {}, headers={'X-ETLP-Protocol': '1'})
        self.assertEqual(status, 422)
        self.assertEqual(json.loads(body), {'error': 'mpv_not_configured'})
        self.assertFalse(http_server.player_is_running)

    def test_removed_download_and_sparse_routes_always_return_404(self):
        for route in ('/dl', '/gui', '/pl', '/action/sparse_file'):
            for suffix in ('', '/'):
                with self.subTest(path=route + suffix), \
                        mock.patch.object(http_server, '_start_playback_thread') as start:
                    status, _ = self._post(
                        route + suffix, {'name': 'movie.mkv', 'size': 500, 'gui_cmd': 'play'},
                        headers={'X-ETLP-Protocol': '1'})
                    self.assertEqual(status, 404)
                    start.assert_not_called()

    def test_old_task_manager_request_does_not_start_a_player(self):
        with mock.patch.object(http_server, '_start_playback_thread') as start:
            status, _ = self._post('/embyToLocalPlayer', {'showTaskManager': True},
                                   headers={'X-ETLP-Protocol': '1'})
        self.assertEqual(status, 400)
        start.assert_not_called()

    def test_media_extension_requires_dot_suffix(self):
        allowed = http_server.UserScriptRequestHandler._is_allowed_media_extension
        self.assertTrue(allowed('movie.mp4'))
        self.assertFalse(allowed('notmp4'))
        self.assertFalse(allowed('movie.mp4.bak'))

    def test_options_does_not_enable_cors(self):
        request = urllib.request.Request(self.base_url + '/openFolder', method='OPTIONS')
        with self.assertRaises(urllib.error.HTTPError) as context:
            urllib.request.urlopen(request, timeout=3)
        self.assertEqual(context.exception.code, 403)
        self.assertNotIn('Access-Control-Allow-Origin', context.exception.headers)

    def _start_play_data(self):
        return {
            'server': 'emby', 'scheme': 'https', 'api_key': 'token',
            'total_sec': 3000, 'basename': 'movie.mkv',
            'file_path': 'movie.mkv',
            'media_path': 'movie.mkv',
            'start_sec': 0,
            'sub_file': None,
            'media_title': 'movie',
            'mount_disk_mode': False,
            'use_strm_cd2_url': False,
            'netloc': 'media.example',
        }

    def test_second_play_request_returns_playback_busy_conflict(self):
        http_server.player_is_running = True
        try:
            with mock.patch.object(http_server.configs, 'update'), \
                    mock.patch.object(http_server, 'parse_received_data_emby', return_value=self._start_play_data()):
                status, body = self._post(
                    '/embyToLocalPlayer', {},
                    headers={'X-ETLP-Protocol': '1'})
        finally:
            http_server.player_is_running = False
            http_server._current_playback_lease = None
        self.assertEqual(status, 409)
        self.assertEqual(json.loads(body), {'error': 'playback_busy'})

    def test_two_playback_requests_only_one_is_started(self):
        started = []
        started_lock = threading.Lock()

        class FakeThread:
            def __init__(self, *, target, args, daemon):
                self.target = target
                self.args = args
                self.daemon = daemon

            def start(self):
                with started_lock:
                    started.append(self)

        results = []
        barrier = threading.Barrier(2)
        data = self._start_play_data()

        def submit_playback():
            barrier.wait()
            try:
                http_server._start_playback_thread(data)
            except http_server.PlaybackBusyError:
                results.append('busy')
            else:
                results.append('started')

        workers = [threading.Thread(target=submit_playback) for _ in range(2)]
        with mock.patch.object(http_server.threading, 'Thread', FakeThread), \
                mock.patch.object(http_server, 'resolve_mpv_executable', return_value='mpv.exe'):
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(timeout=2)

        try:
            self.assertEqual(sorted(results), ['busy', 'started'])
            self.assertEqual(len(started), 1)
            self.assertIs(started[0].target, http_server.start_play)
            self.assertIs(started[0].args[0], data)
        finally:
            lease = http_server._current_playback_lease
            if lease is not None:
                http_server._release_playback_lease(lease)

    def test_mpv_without_ipc_holds_playback_until_process_exits(self):
        process_started = threading.Event()
        process_exit = threading.Event()

        class FakeProcess:
            pid = 12345

            def wait(self):
                process_started.set()
                process_exit.wait(timeout=2)
                return 0

        episode_thread = mock.Mock()
        process = FakeProcess()
        data = self._start_play_data()
        worker = threading.Thread(target=http_server.start_play, args=(data,))
        try:
            with mock.patch.object(http_server, 'ThreadWithReturnValue', return_value=episode_thread), \
                    mock.patch.object(http_server, 'get_player_cmd', return_value=['mpv.exe', 'movie.mkv']), \
                    mock.patch.object(players.subprocess, 'Popen', return_value=process) as popen, \
                    mock.patch.object(players, 'init_player_instance', return_value=None), \
                    mock.patch.object(players, 'activate_window_by_pid'):
                worker.start()
                self.assertTrue(process_started.wait(timeout=2))
                self.assertTrue(http_server.player_is_running)
                self.assertEqual(http_server.start_play(data), {'error': 'playback_busy'})
                popen.assert_called_once()
                self.assertEqual(popen.call_args.args[0][:2], ['mpv.exe', 'movie.mkv'])
                process_exit.set()
                worker.join(timeout=2)
                self.assertFalse(worker.is_alive())
                self.assertFalse(http_server.player_is_running)

                self.assertIsNone(http_server.start_play(data))
                self.assertEqual(popen.call_count, 2)
        finally:
            process_exit.set()
            worker.join(timeout=2)
            lease = http_server._current_playback_lease
            if lease is not None:
                http_server._release_playback_lease(lease)

    def test_mpv_launch_failure_releases_playback(self):
        episode_thread = mock.Mock()
        data = self._start_play_data()
        with mock.patch.object(http_server, 'ThreadWithReturnValue', return_value=episode_thread), \
                mock.patch.object(http_server, 'get_player_cmd', return_value=['mpv.exe', 'movie.mkv']), \
                mock.patch.object(players.subprocess, 'Popen', side_effect=OSError('start failed')), \
                mock.patch.object(players, 'init_player_instance', return_value=None), \
                    mock.patch.object(players, 'activate_window_by_pid'):
            with self.assertRaises(OSError):
                http_server.start_play(data)
        self.assertFalse(http_server.player_is_running)

    def test_start_play_resets_player_is_running_when_get_player_cmd_fails(self):
        raw = ConfigParser()
        raw.read_dict({'dev': {}})
        with mock.patch.object(http_server, 'player_is_running', False), \
                mock.patch.object(http_server.configs, 'raw', raw), \
                mock.patch.object(http_server, 'ThreadWithReturnValue') as thread_cls, \
                mock.patch.object(http_server, 'get_player_cmd', side_effect=RuntimeError('boom')):
            with self.assertRaises(RuntimeError):
                http_server.start_play(self._start_play_data())
            self.assertFalse(http_server.player_is_running)
        thread_cls.assert_not_called()

    def test_start_play_resets_player_is_running_when_player_start_fails(self):
        raw = ConfigParser()
        raw.read_dict({'dev': {}})
        manager = mock.Mock()
        manager.start_player.side_effect = RuntimeError('start failed')
        with mock.patch.object(http_server, 'player_is_running', False), \
                mock.patch.object(http_server.configs, 'raw', raw), \
                mock.patch.object(http_server, 'ThreadWithReturnValue'), \
                mock.patch.object(http_server, 'get_player_cmd', return_value=['mpv.exe', 'movie.mkv']), \
                mock.patch.object(http_server, 'PlayerManager', return_value=manager), \
                mock.patch.object(http_server.configs, 'check_str_match', return_value=True):
            with self.assertRaises(RuntimeError):
                http_server.start_play(self._start_play_data())
            self.assertFalse(http_server.player_is_running)

    def test_start_play_resets_player_is_running_when_stop_sec_fails(self):
        raw = ConfigParser()
        raw.read_dict({'dev': {}})
        manager = mock.Mock(player_kwargs={'mpv': object()})
        with mock.patch.object(http_server, 'get_player_cmd', return_value=['mpv.exe', 'movie.mkv']), \
                mock.patch.object(http_server, 'PlayerManager', return_value=manager), \
                mock.patch.object(http_server, 'stop_sec_mpv', side_effect=RuntimeError('stop failed')), \
                mock.patch.object(http_server.configs, 'check_str_match', return_value=False):
            with self.assertRaises(RuntimeError):
                http_server.start_play(self._start_play_data())
            self.assertFalse(http_server.player_is_running)
            manager.stop_realtime_playing_feedback.assert_called_once()

    def test_start_play_resets_player_is_running_when_playlist_join_fails(self):
        raw = ConfigParser()
        raw.read_dict({'dev': {}})
        manager = mock.Mock()
        thread = mock.Mock()
        thread.join.side_effect = RuntimeError('list failed')
        with mock.patch.object(http_server, 'player_is_running', False), \
                mock.patch.object(http_server.configs, 'raw', raw), \
                mock.patch.object(http_server, 'ThreadWithReturnValue', return_value=thread), \
                mock.patch.object(http_server, 'get_player_cmd', return_value=['mpv.exe', 'movie.mkv']), \
                mock.patch.object(http_server, 'PlayerManager', return_value=manager), \
                mock.patch.object(http_server.configs, 'check_str_match', return_value=True):
            with self.assertRaises(RuntimeError):
                http_server.start_play(self._start_play_data())
            self.assertFalse(http_server.player_is_running)

    def test_playlist_request_defers_gateway_registration_with_original_disk_settings(self):
        data = dict(self._start_play_data(), mount_disk_mode=True, use_strm_cd2_url=True)
        manager = mock.Mock(player_kwargs={'mpv': object()})
        with mock.patch.object(http_server, 'list_episodes', return_value=[data]) as fetch, \
                mock.patch.object(http_server, 'get_player_cmd', return_value=['mpv.exe', 'movie.mkv']), \
                mock.patch.object(http_server, 'PlayerManager', return_value=manager), \
                mock.patch.object(http_server.configs, 'check_str_match', return_value=True):
            http_server.start_play(data)
        fetch.assert_called_once_with(data, defer_cd2=True)
        self.assertTrue(data['mount_disk_mode'])
        self.assertFalse(manager.start_player.call_args.kwargs['mount_disk_mode'])
        manager.playlist_add.assert_called_once_with(eps_data=[data])

    def test_single_playback_finishes_once_without_requesting_a_playlist(self):
        data = self._start_play_data()
        data.update(server='emby', scheme='https', total_sec=3000,
                    _playing_feedback_started=True)
        with mock.patch.object(http_server, 'ThreadWithReturnValue') as thread, \
                mock.patch.object(http_server, 'get_player_cmd', return_value=['mpv.exe', 'movie.mkv']), \
                mock.patch.object(http_server, 'stop_sec_mpv', return_value=100), \
                mock.patch.object(http_server, 'PlayerManager', return_value=mock.Mock(player_kwargs={'mpv': object()})), \
                mock.patch.object(http_server.configs, 'check_str_match', return_value=False), \
                mock.patch.object(http_server, 'realtime_playing_request_sender', return_value=True) as end, \
                mock.patch.object(http_server, 'update_server_playback_progress') as update:
            http_server.start_play(data)
        thread.assert_not_called()
        data.pop('_playing_feedback_started')
        end.assert_called_once_with(data=data, cur_sec=100, method='end', is_paused=False)
        update.assert_not_called()
        self.assertFalse(http_server.player_is_running)

    def test_start_play_failed_realtime_stop_uses_full_fallback_for_short_unknown_watch(self):
        raw = ConfigParser()
        raw.read_dict({'dev': {}})
        thread = mock.Mock()
        thread.join.return_value = [{'file_path': 'movie.mkv'}]
        feedback_manager = mock.Mock()
        feedback_manager.player_kwargs = {'mpv': object()}
        stop_sec = mock.Mock(return_value=10)
        data = self._start_play_data()
        data.update({
            'server': 'emby',
            'scheme': 'https',
            'total_sec': 86400,
            '_playing_feedback_started': True,
        })
        with mock.patch.object(http_server, 'player_is_running', False), \
                mock.patch.object(http_server.configs, 'raw', raw), \
                mock.patch.object(http_server, 'ThreadWithReturnValue', return_value=thread), \
                mock.patch.object(http_server, 'get_player_cmd', return_value=['mpv.exe', 'movie.mkv']), \
                mock.patch.object(http_server, 'stop_sec_mpv', stop_sec), \
                mock.patch.object(http_server, 'PlayerManager', return_value=feedback_manager), \
                mock.patch.object(http_server.configs, 'check_str_match', return_value=False), \
                mock.patch.object(http_server, 'realtime_playing_request_sender', return_value=False), \
                mock.patch.object(http_server, 'update_server_playback_progress') as update:
            http_server.start_play(data)

        data.pop('_playing_feedback_started')
        update.assert_called_once_with(stop_sec=10, data=data)
        self.assertNotIn('update_success', data)
        self.assertFalse(http_server.player_is_running)


class HttpServerShutdownTests(unittest.TestCase):
    def setUp(self):
        self.server = http_server.ThreadingHTTPServer(
            ('127.0.0.1', 0), http_server.UserScriptRequestHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f'http://127.0.0.1:{self.server.server_address[1]}'

    def tearDown(self):
        if self.thread.is_alive():
            self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def _post(self, path, *, headers=None):
        request = urllib.request.Request(
            self.base_url + path, data=b'{}', method='POST',
            headers={'Content-Type': 'application/json', **(headers or {})})
        try:
            with urllib.request.urlopen(request, timeout=3) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    def test_shutdown_returns_ack_and_stops_server(self):
        with mock.patch.object(http_server.configs, 'update'):
            status, body = self._post(
                '/shutdown/', headers={'X-ETLP-Protocol': '1'})

        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {'shutdown': True})
        self.thread.join(timeout=2)
        self.assertFalse(self.thread.is_alive())

    def test_shutdown_rejects_missing_protocol_header(self):
        with mock.patch.object(http_server.configs, 'update'):
            status, _ = self._post('/shutdown')

        self.assertEqual(status, 403)
        self.assertTrue(self.thread.is_alive())

    def test_shutdown_rejects_error_route(self):
        with mock.patch.object(http_server.configs, 'update'):
            status, _ = self._post(
                '/shutdown.evil', headers={'X-ETLP-Protocol': '1'})

        self.assertEqual(status, 404)
        self.assertTrue(self.thread.is_alive())

    def test_shutdown_rejects_non_loopback_client(self):
        handler = object.__new__(http_server.UserScriptRequestHandler)
        handler.command = 'POST'
        handler.path = '/shutdown/'
        handler.client_address = ('192.0.2.11', 12345)
        handler.headers = {
            'Content-Type': 'application/json',
            'X-ETLP-Protocol': '1',
        }
        handler.server = SimpleNamespace(shutdown=mock.Mock())
        handler._send_error = mock.Mock()
        handler._read_json_body = mock.Mock()

        http_server.UserScriptRequestHandler.do_POST(handler)

        handler._send_error.assert_called_once_with(
            403, 'local action requires a loopback client')
        handler._read_json_body.assert_not_called()
        handler.server.shutdown.assert_not_called()

    def test_shutdown_is_scheduled_after_response_on_daemon_thread(self):
        handler = object.__new__(http_server.UserScriptRequestHandler)
        handler.command = 'POST'
        handler.path = '/shutdown'
        handler.client_address = ('127.0.0.1', 12345)
        handler.headers = {
            'Content-Type': 'application/json',
            'X-ETLP-Protocol': '1',
        }
        handler.server = SimpleNamespace(shutdown=mock.Mock())
        handler._read_json_body = mock.Mock(return_value={})
        handler._send_json_response = mock.Mock()

        with mock.patch.object(http_server.configs, 'update'), \
                mock.patch.object(http_server.threading, 'Thread') as thread_cls:
            http_server.UserScriptRequestHandler.do_POST(handler)

        handler._send_json_response.assert_called_once_with({'shutdown': True})
        thread_cls.assert_called_once_with(
            target=handler.server.shutdown, daemon=True)
        thread_cls.return_value.start.assert_called_once_with()


if __name__ == '__main__':
    unittest.main()
