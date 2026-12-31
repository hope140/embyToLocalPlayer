import hashlib
import json
import subprocess
import socket
import sys
import threading
import time
import unittest
import types
from pathlib import Path
from unittest import mock
from zipfile import ZipFile

from utils.emby_session_api import (
    EmbySessionError,
    EmbySessionApi,
    derive_control_device_id,
    remote_control_enabled,
)
from utils.data_parser import _extract_auth_identity
from utils.players import get_mpv_snapshot
from utils.player_manager import PrefetchManager
import utils.remote_control_client as remote_control_client_module
from utils.remote_control_client import RemoteControlClient


ROOT = Path(__file__).resolve().parents[1]


class FakePlayer:
    def __init__(self):
        self.position = 10.0
        self.paused = False
        self.duration = 120.0
        self.speed = 1.0
        self.media_title = 'episode.mkv'
        self.commands = []

    def command(self, *args):
        self.commands.append(args)
        if args[:2] == ('get_property', 'time-pos'):
            return self.position
        if args[:2] == ('get_property', 'pause'):
            return self.paused
        if args[:2] == ('get_property', 'duration'):
            return self.duration
        if args[:2] == ('get_property', 'media-title'):
            return self.media_title
        if args[:2] == ('get_property', 'speed'):
            return self.speed
        if args[:2] == ('set_property', 'pause'):
            self.paused = bool(args[2])
        elif args and args[0] == 'seek':
            self.position = float(args[1])
        return None


class DelayedPausePlayer(FakePlayer):
    """Fake mpv whose pause property settles after several reads."""

    def __init__(self, pause_apply_after_reads):
        super().__init__()
        self.pause_apply_after_reads = pause_apply_after_reads
        self._pending_pause = None
        self._pause_reads = 0

    def command(self, *args):
        if args[:2] == ('set_property', 'pause'):
            self.commands.append(args)
            self._pending_pause = bool(args[2])
            self._pause_reads = 0
            return None
        if args[:2] == ('get_property', 'pause'):
            if self._pending_pause is not None:
                self._pause_reads += 1
                if self._pause_reads >= self.pause_apply_after_reads:
                    self.paused = self._pending_pause
                    self._pending_pause = None
            return self.paused
        return super().command(*args)


class FakeSessionApi:
    client_name = 'embyToLocalPlayer'
    device_name = 'remote-control'
    client_version = '1.0'
    control_device_id = derive_control_device_id('browser', 'session')
    play_session_id = 'session'
    websocket_url = 'ws://example.test/embywebsocket'
    websocket_headers = []
    session_id = 'server-session'

    def __init__(self):
        self.reports = []
        self.capabilities = []
        self.sessions = 0
        self.calls = []
        self.find_results = []
        self.item_id = 'item-1'
        self.media_source_id = 'source-1'

    def find_session(self, play_session_id=None):
        self.sessions += 1
        self.calls.append(('find_session', play_session_id))
        if self.find_results:
            return self.find_results.pop(0)
        return {'Id': self.session_id}

    def declare_capabilities(self, session_id=None, full=True):
        self.calls.append(('declare_capabilities', session_id, full))
        self.capabilities.append((session_id, full))

    def report_playing(self, **kwargs):
        self.reports.append(('playing', kwargs))

    def report_progress(self, **kwargs):
        self.reports.append(('progress', kwargs))

    def report_stopped(self, **kwargs):
        self.reports.append(('stopped', kwargs))

    def switch_playback_item(self, item_id=None, media_source_id=None):
        self.calls.append(('switch_playback_item', item_id, media_source_id))
        if item_id is not None:
            self.item_id = item_id
        if media_source_id is not None:
            self.media_source_id = media_source_id


class FakeWebSocket:
    def __init__(self):
        self.sent = []
        self.closed = False
        self.messages = []

    def send(self, value):
        self.sent.append(json.loads(value))

    def recv(self):
        if self.messages:
            return self.messages.pop(0)
        raise TimeoutError()

    def ping(self):
        return None

    def close(self):
        self.closed = True


class ControlFrameWebSocket(FakeWebSocket):
    """Small websocket-client-compatible double exposing control frames."""

    def __init__(self):
        super().__init__()
        self.frames = []
        self.pings = []
        self.pongs = []

    def ping(self, payload=b''):
        self.pings.append(payload)

    def pong(self, payload=b''):
        self.pongs.append(payload)

    def recv_data(self, control_frame=False):
        if self.frames:
            return self.frames.pop(0)
        raise socket.timeout()


class EmbySessionApiTests(unittest.TestCase):
    def test_remote_control_switch_is_independent(self):
        self.assertTrue(remote_control_enabled({"server": "emby"}))
        self.assertFalse(remote_control_enabled({"remote_control_enabled": False}))
        self.assertTrue(remote_control_enabled({"remote_control_enabled": True}))

    def test_remote_control_constructor_override_wins(self):
        self.assertFalse(remote_control_enabled(
            {"remote_control_enabled": True}, override=False,
        ))

    def test_device_id_is_stable_and_session_specific(self):
        first = derive_control_device_id('browser', 'one')
        self.assertEqual(first, derive_control_device_id('browser', 'one'))
        self.assertNotEqual(first, derive_control_device_id('browser', 'two'))
        self.assertNotEqual(first, derive_control_device_id('other-browser', 'one'))
        self.assertLessEqual(len(first), 32)

    def test_headers_do_not_forward_browser_authorization(self):
        requests = []

        def request(url, **kwargs):
            requests.append((url, kwargs))
            return {'Items': []}

        api = EmbySessionApi({
            'scheme': 'https', 'netloc': 'media.test', 'api_key': 'token',
            'device_id': 'browser', 'play_session_id': 'one',
            'item_id': 'item', 'media_source_id': 'source',
        }, request_func=request)
        api.get_sessions()
        headers = requests[0][1]['headers']
        self.assertEqual(headers['X-Emby-Device-Id'], api.control_device_id)
        self.assertNotIn('Authorization', headers)
        self.assertNotIn('Cookie', headers)

    def test_headers_bind_explicit_user_context(self):
        requests = []

        def request(url, **kwargs):
            requests.append((url, kwargs))
            return {'Items': []}

        api = EmbySessionApi({
            'scheme': 'https', 'netloc': 'media.test', 'api_key': 'token',
            'user_id': 'user-1', 'play_session_id': 'one',
        }, request_func=request)
        api.get_sessions()
        headers = requests[0][1]['headers']
        self.assertEqual(headers['X-Emby-User-Id'], 'user-1')
        self.assertIn('UserId="user-1"', headers['X-Emby-Authorization'])
        self.assertIn('X-Emby-User-Id: user-1', api.websocket_headers)
        api.report_playing(position_sec=1)
        self.assertEqual(requests[-1][1]['_json']['UserId'], 'user-1')

    def test_http_and_websocket_share_token_auth_identity_defaults(self):
        api = EmbySessionApi({
            'scheme': 'https', 'netloc': 'media.test', 'api_key': 'token',
            'play_session_id': 'one',
        })
        self.assertEqual(api.client_name, 'Emby Web')
        self.assertEqual(api.device_name, 'embyToLocalPlayer')
        self.assertEqual(api.auth_headers['X-Emby-Client'], api.client_name)
        self.assertEqual(api.auth_headers['X-Emby-Device-Name'], api.device_name)
        self.assertIn(
            f'X-Emby-Client: {api.client_name}', api.websocket_headers,
        )
        self.assertIn(
            f'X-Emby-Device-Name: {api.device_name}', api.websocket_headers,
        )

    def test_auth_identity_fields_override_token_compatible_fallback(self):
        api = EmbySessionApi({
            'scheme': 'https', 'netloc': 'media.test', 'api_key': 'token',
            'auth_client_name': 'Brand Web',
            'auth_device_name': 'brand-player',
            'auth_client_version': '9.1.0',
        })
        self.assertEqual(api.client_name, 'Brand Web')
        self.assertEqual(api.device_name, 'brand-player')
        self.assertEqual(api.client_version, '9.1.0')
        self.assertIn('Client="Brand Web"', api.auth_headers['X-Emby-Authorization'])
        self.assertIn('Device="brand-player"', api.auth_headers['X-Emby-Authorization'])

    def test_auth_identity_uses_only_scalar_api_client_metadata(self):
        identity = _extract_auth_identity({
            '_appName': 'Emby Web',
            '_deviceName': 'embyToLocalPlayer',
            '_appVersion': '',
            '_serverVersion': '4.9.0.30',
            '_userAuthInfo': {'AccessToken': 'not-read'},
        })
        self.assertEqual(identity, {
            'auth_client_name': 'Emby Web',
            'auth_device_name': 'embyToLocalPlayer',
            'auth_client_version': '4.9.0.30',
        })
        self.assertEqual(_extract_auth_identity({
            '_appName': {'nested': 'ignored'},
            '_deviceName': 'bad\nheader',
            '_appVersion': object(),
            '_serverVersion': '1.0',
        }), {
            'auth_client_name': '',
            'auth_device_name': '',
            'auth_client_version': '1.0',
        })

    def test_server_version_is_identity_version_fallback(self):
        api = EmbySessionApi({
            'scheme': 'https', 'netloc': 'media.test', 'api_key': 'token',
            'server_version': '4.9.0.30',
        })
        self.assertEqual(api.client_version, '4.9.0.30')

    def test_websocket_url_preserves_reverse_proxy_prefix(self):
        api = EmbySessionApi({
            'host': 'https://media.test/media', 'api_key': 'token',
            'device_id': 'browser', 'play_session_id': 'one',
        })
        self.assertTrue(api.websocket_url.startswith(
            'wss://media.test/media/embywebsocket?'
        ))
        self.assertTrue(api.http_base_url.endswith('/media/emby'))

    def test_websocket_url_handles_explicit_emby_api_root(self):
        api = EmbySessionApi({
            'host': 'https://media.test/media/emby', 'api_key': 'token',
            'device_id': 'browser', 'play_session_id': 'one',
        })
        self.assertTrue(api.websocket_url.startswith(
            'wss://media.test/media/embywebsocket?'
        ))
        self.assertTrue(api.http_base_url.endswith('/media/emby'))

    def test_capabilities_endpoint_uses_query_session_id(self):
        requests = []

        def request(url, **kwargs):
            requests.append((url, kwargs))
            return {}

        api = EmbySessionApi({
            'scheme': 'https', 'netloc': 'media.test', 'api_key': 'token',
            'device_id': 'browser', 'play_session_id': 'one',
        }, request_func=request)
        api.declare_capabilities(session_id='server-session')
        self.assertTrue(requests[0][0].endswith('/emby/Sessions/Capabilities/Full'))
        self.assertNotIn('server-session', requests[0][0])
        self.assertEqual(requests[0][1]['params'], {'Id': 'server-session'})
        self.assertEqual(
            requests[0][1]['_json']['SupportedCommands'],
            ['PlayPause', 'Stop', 'Pause', 'Unpause', 'Seek', 'DisplayMessage'],
        )

    def test_capabilities_endpoint_uses_query_session_id_for_non_full(self):
        requests = []

        def request(url, **kwargs):
            requests.append((url, kwargs))
            return {}

        api = EmbySessionApi({
            'scheme': 'https', 'netloc': 'media.test', 'api_key': 'token',
        }, request_func=request)
        api.declare_capabilities(session_id='server-session', full=False)
        self.assertTrue(requests[0][0].endswith('/emby/Sessions/Capabilities'))
        self.assertEqual(requests[0][1]['params'], {'Id': 'server-session'})

    def test_capabilities_endpoint_rejects_empty_session_id_without_request(self):
        requests = []

        def request(url, **kwargs):
            requests.append((url, kwargs))
            return {}

        api = EmbySessionApi({
            'scheme': 'https', 'netloc': 'media.test', 'api_key': 'token',
        }, request_func=request)
        with self.assertRaises(EmbySessionError):
            api.declare_capabilities(session_id='  ')
        with self.assertRaises(EmbySessionError):
            api.declare_capabilities()
        self.assertEqual(requests, [])


def _bind_realtime(client, primary):
    sync = client.realtime_sync
    sync.handle_message('WatchTogetherV2Invite', {
        'Version': 2, 'Mode': 'bind', 'IsPrimary': primary, 'RoomId': 'r', 'InviteId': 'i',
    })
    sample = client._snapshot()
    sync.handle_message('WatchTogetherV2Target', {
        'Version': 2, 'InviteId': 'i', 'RoomId': 'r', 'Epoch': 'g', 'Rev': 1, 'MediaRev': 1,
        'ItemId': client.session_api.item_id, 'MediaSourceId': client.session_api.media_source_id,
        'IsPrimary': primary, 'Intent': 'pause' if sample['is_paused'] else 'play',
        'AnchorMs': round(sample['position_sec'] * 1000), 'AnchorServerMs': 0,
    })


class RemoteControlClientTests(unittest.TestCase):
    def setUp(self):
        self.player = FakePlayer()
        self.api = FakeSessionApi()
        self.ws = FakeWebSocket()
        self.client = RemoteControlClient(
            {'server': 'emby', 'remote_control_enabled': True},
            player=self.player, session_api=self.api, enabled=True,
            ws_factory=lambda *args, **kwargs: self.ws,
            report_interval=10, heartbeat_interval=100,
        )

    def test_playstate_and_display_message_commands(self):
        self.assertTrue(self.client.handle_message(json.dumps({
            'MessageType': 'Playstate', 'Data': json.dumps({'Command': 'Pause'})
        })))
        self.assertTrue(self.player.paused)
        self.assertTrue(self.client.handle_message(json.dumps({
            'MessageType': 'Playstate', 'Data': json.dumps({'Command': 'Unpause'})
        })))
        self.assertFalse(self.player.paused)
        self.assertTrue(self.client.handle_message(json.dumps({
            'MessageType': 'Playstate',
            'Data': json.dumps({'Command': 'Seek', 'SeekPositionTicks': 50 * 10 ** 7}),
        })))
        self.assertEqual(self.player.position, 50)
        self.assertTrue(self.client.handle_message(json.dumps({
            'MessageType': 'GeneralCommand',
            'Data': json.dumps({'Name': 'DisplayMessage',
                                'Arguments': {'Text': 'hello', 'TimeoutMs': 1000}}),
        })))
        self.assertIn(('show-text', 'hello', 1000), self.player.commands)

    def test_snapshot_poll_is_throttled(self):
        self.client._next_snapshot_at = 1.0
        with mock.patch.object(self.client, '_report_snapshot') as report:
            self.assertFalse(self.client._poll_snapshot_if_due(now=0.9))
            report.assert_not_called()

            self.assertTrue(self.client._poll_snapshot_if_due(now=1.0))
            report.assert_called_once_with()
            self.assertAlmostEqual(
                self.client._next_snapshot_at,
                1.0 + self.client.snapshot_interval,
            )

            self.assertFalse(self.client._poll_snapshot_if_due(now=1.1))
            self.assertTrue(self.client._poll_snapshot_if_due(
                now=1.0 + self.client.snapshot_interval,
            ))
            self.assertEqual(report.call_count, 2)

    def test_playpause_toggles_paused_player_and_reports_ack(self):
        self.player.paused = True
        self.client.publish_snapshot(
            {'position_sec': 10, 'is_paused': True}, now=0,
        )
        reports_before = len(self.api.reports)
        self.assertTrue(self.client.handle_message(json.dumps({
            'MessageType': 'Playstate',
            'Data': json.dumps({'Command': 'PLAYPAUSE'}),
        })))
        self.assertFalse(self.player.paused)
        self.assertEqual(self.api.reports[-1][0], 'progress')
        self.assertEqual(self.api.reports[-1][1]['event_name'], 'Unpause')
        self.assertGreater(len(self.api.reports), reports_before)

        self.assertTrue(self.client.handle_message(json.dumps({
            'MessageType': 'Playstate',
            'Data': json.dumps({'Command': 'PlayPause'}),
        })))
        self.assertTrue(self.player.paused)
        self.assertEqual(self.api.reports[-1][0], 'progress')
        self.assertEqual(self.api.reports[-1][1]['event_name'], 'Pause')

    def test_playpause_with_invalid_snapshot_fails_without_report(self):
        reports_before = len(self.api.reports)
        with mock.patch.object(
            self.client, '_snapshot', side_effect=RuntimeError('snapshot failed')
        ), mock.patch.object(
            remote_control_client_module, 'mpv_set_pause'
        ) as set_pause:
            self.assertFalse(self.client.handle_message(json.dumps({
                'MessageType': 'Playstate',
                'Data': json.dumps({'Command': 'PlayPause'}),
            })))
        set_pause.assert_not_called()
        self.assertEqual(len(self.api.reports), reports_before)

    def test_pause_confirmation_uses_delayed_state_for_report(self):
        player = DelayedPausePlayer(pause_apply_after_reads=3)
        api = FakeSessionApi()
        client = RemoteControlClient(
            {'server': 'emby', 'remote_control_enabled': True},
            player=player, session_api=api, enabled=True,
        )
        self.assertTrue(client.publish_snapshot(
            {'position_sec': 10, 'is_paused': False}, now=0,
        ))
        self.assertTrue(client.handle_message(json.dumps({
            'MessageType': 'Playstate',
            'Data': json.dumps({'Command': 'Pause'}),
        })))
        self.assertTrue(player.paused)
        self.assertEqual(api.reports[-1][0], 'progress')
        self.assertTrue(api.reports[-1][1]['is_paused'])
        self.assertEqual(api.reports[-1][1]['event_name'], 'Pause')

    def test_pause_confirmation_timeout_does_not_report_old_state(self):
        player = DelayedPausePlayer(pause_apply_after_reads=1000000)
        api = FakeSessionApi()
        client = RemoteControlClient(
            {'server': 'emby', 'remote_control_enabled': True},
            player=player, session_api=api, enabled=True,
        )
        self.assertTrue(client.publish_snapshot(
            {'position_sec': 10, 'is_paused': False}, now=0,
        ))
        reports_before = len(api.reports)
        with mock.patch.object(
            remote_control_client_module, '_PAUSE_CONFIRM_TIMEOUT', 0.03,
        ), mock.patch.object(
            remote_control_client_module, '_PAUSE_CONFIRM_INTERVAL', 0.005,
        ):
            self.assertFalse(client.handle_message(json.dumps({
                'MessageType': 'Playstate',
                'Data': json.dumps({'Command': 'Pause'}),
            })))
        self.assertFalse(player.paused)
        self.assertEqual(len(api.reports), reports_before)

    def test_identity_uses_emby_pipe_delimited_data(self):
        self.assertTrue(self.client._send_identity(self.ws))
        self.assertEqual(self.ws.sent[0]['MessageType'], 'Identity')
        self.assertEqual(
            self.ws.sent[0]['Data'],
            'embyToLocalPlayer|%s|1.0|remote-control'
            % self.api.control_device_id,
        )

    def test_playstate_accepts_case_insensitive_actual_data_fields(self):
        self.assertTrue(self.client.handle_message(json.dumps({
            'messagetype': 'PLAYSTATE',
            'data': json.dumps({
                'command': 'PAUSE', 'playsessionid': 'session',
            }),
        })))
        self.assertTrue(self.player.paused)

    def test_playstate_session_mismatch_logs_safe_reason_and_does_not_execute(self):
        with mock.patch.object(remote_control_client_module.logger, 'info') as info:
            self.assertFalse(self.client.handle_message(json.dumps({
                'MessageType': 'Playstate',
                'Data': json.dumps({
                    'Command': 'Pause', 'PlaySessionId': 'other-session',
                }),
            })))
        self.assertFalse(self.player.paused)
        log_text = ' '.join(
            ' '.join(str(arg) for arg in call.args)
            for call in info.call_args_list
        )
        self.assertIn('play_session_mismatch', log_text)
        self.assertNotIn('other-session', log_text)

    def test_pause_and_small_seek_force_progress_reports(self):
        self.client.publish_snapshot(
            {'position_sec': 10, 'is_paused': False}, now=0,
        )
        self.assertTrue(self.client.handle_message(json.dumps({
            'MessageType': 'Playstate', 'Data': json.dumps({'Command': 'Pause'}),
        })))
        self.assertEqual(self.api.reports[-1][0], 'progress')
        pause_report_count = len(self.api.reports)
        self.assertTrue(self.client.handle_message(json.dumps({
            'MessageType': 'Playstate',
            'Data': json.dumps({'Command': 'Seek', 'SeekPositionSeconds': 11}),
        })))
        self.assertEqual(self.player.position, 11)
        self.assertEqual(len(self.api.reports), pause_report_count + 1)
        self.assertEqual(self.api.reports[-1][0], 'progress')

    def test_failed_command_does_not_force_progress_report(self):
        self.client.publish_snapshot(
            {'position_sec': 10, 'is_paused': False}, now=0,
        )
        with mock.patch.object(
            remote_control_client_module, 'mpv_set_pause', return_value=False
        ) as set_pause, mock.patch.object(self.client, '_report_snapshot') as report:
            self.assertFalse(self.client.handle_message(json.dumps({
                'MessageType': 'Playstate', 'Data': json.dumps({'Command': 'Pause'}),
            })))
        set_pause.assert_called_once_with(self.player, True)
        report.assert_not_called()

    def test_stop_without_snapshot_keeps_stopped_report_path(self):
        class StopWithoutSnapshot:
            def __init__(self):
                self.commands = []

            def command(self, *args):
                self.commands.append(args)
                return None

        player = StopWithoutSnapshot()
        client = RemoteControlClient(
            {'server': 'emby', 'remote_control_enabled': True},
            player=player, session_api=self.api, enabled=True,
        )
        with mock.patch.object(client, '_report_snapshot', return_value=False) as report:
            self.assertTrue(client.handle_message(json.dumps({
                'MessageType': 'Playstate', 'Data': json.dumps({'Command': 'Stop'}),
            })))
        report.assert_called_once_with(force=True)
        self.assertEqual(self.api.reports[-1][0], 'stopped')

    def test_stopped_uses_last_same_episode_sample_when_mpv_already_advanced(self):
        self.client.episodes_by_title = {'EP2': {'item_id': 'item-2', 'media_source_id': 'source-2'}}
        self.client.publish_snapshot(dict(media_title='EP1', position_sec=60, is_paused=True, playback_rate=1.5))
        self.player.media_title = 'EP2'
        self.player.position = 1
        self.assertTrue(self.client._report_stopped())
        self.assertEqual(('stopped', dict(position_sec=60, is_paused=True, playback_rate=1.5)),
                         self.api.reports[-1])
        self.assertEqual(('item-1', 'source-1'), (self.api.item_id, self.api.media_source_id))

    def test_stopped_after_new_playing_failure_uses_newly_committed_identity(self):
        self.client.episodes_by_title = {
            'EP1': {'item_id': 'item-1', 'media_source_id': 'source-1'},
            'EP2': {'item_id': 'item-2', 'media_source_id': 'source-2'},
        }
        self.player.media_title = 'EP1'
        self.player.position = 60
        self.client._report_snapshot()
        with mock.patch.object(self.api, 'report_playing', side_effect=TimeoutError):
            self.assertFalse(self.client.publish_snapshot(dict(media_title='EP2', position_sec=1)))
        self.assertTrue(self.client._report_stopped())
        self.assertEqual(('item-2', 'source-2'), (self.api.item_id, self.api.media_source_id))
        self.assertEqual(('stopped', 1), (self.api.reports[-1][0], self.api.reports[-1][1]['position_sec']))

    def test_stopped_uses_remote_load_confirmation_before_first_http_report(self):
        target = self._switch_fixture()
        self.client.episodes_by_title['first'] = {'item_id': 'item-1', 'media_source_id': 'source-1'}
        old = self.client._snapshot()
        self.assertTrue(self.client.handle_message(target))
        with mock.patch.object(self.client, '_snapshot', return_value=old):
            self.assertTrue(self.client._report_stopped())
        self.assertEqual(('2', 's2'), (self.api.item_id, self.api.media_source_id))
        self.assertEqual(('stopped', 52), (self.api.reports[-1][0], self.api.reports[-1][1]['position_sec']))

    def test_stopped_retains_latest_position_when_title_is_unmapped(self):
        self.client.episodes_by_title = {'EP1': {'item_id': 'item-1', 'media_source_id': 'source-1'}}
        self.client.publish_snapshot(dict(media_title='EP1', position_sec=60))
        self.player.media_title = 'unmapped'
        self.player.position = 61
        self.assertTrue(self.client._report_stopped())
        self.assertEqual(61, self.api.reports[-1][1]['position_sec'])

    def test_stopped_rejects_different_media_without_any_matching_sample(self):
        self.client.episodes_by_title = {
            'EP2': {'item_id': 'item-2', 'media_source_id': 'source-2'},
            'partial': {'item_id': 'item-3'},
        }
        for title in ('EP2', 'partial'):
            self.player.media_title = title
            self.assertFalse(self.client._report_stopped())
        with mock.patch.object(self.client, '_snapshot', return_value=None):
            self.assertFalse(self.client._report_stopped())
            self.assertEqual([], self.api.reports)
            self.assertFalse(self.client._stopped_reported)
            self.client.publish_snapshot(dict(media_title='EP1', position_sec=50))
            self.assertTrue(self.client._report_stopped())
            self.assertEqual(50, self.api.reports[-1][1]['position_sec'])

    def test_stopped_never_reuses_position_from_preceding_identity(self):
        self.client.episodes_by_title = {'EP1': {'item_id': 'item-1', 'media_source_id': 'source-1'}}
        self.player.media_title = 'EP1'
        self.client._report_snapshot()
        self.api.switch_playback_item(item_id='item-1', media_source_id='another-source')
        self.assertFalse(self.client._report_stopped())
        self.assertEqual(['playing'], [k for k, _ in self.api.reports])

    def test_pause_seek_and_stopped_reports(self):
        self.assertTrue(self.client.publish_snapshot(
            {'position_sec': 10, 'is_paused': False}, now=0,
        ))
        self.assertEqual(self.api.reports[0][0], 'playing')
        self.assertTrue(self.client.publish_snapshot(
            {'position_sec': 10, 'is_paused': True}, now=1,
        ))
        self.assertEqual(self.api.reports[-1][1]['event_name'], 'Pause')
        self.assertTrue(self.client.publish_snapshot(
            {'position_sec': 40, 'is_paused': True}, now=2,
        ))
        self.assertEqual(self.api.reports[-1][1]['event_name'], 'TimeUpdate')

    def test_initial_playing_resolves_session_before_capabilities(self):
        self.client.publish_snapshot(
            {'position_sec': 10, 'is_paused': False}, now=0,
        )
        self.client._declare_capabilities()
        self.assertEqual(
            self.api.calls[:2],
            [('find_session', 'session'), ('declare_capabilities', 'server-session', True)],
        )
        self.assertEqual(self.api.capabilities, [('server-session', True)])

    def test_capabilities_lookup_failure_remains_retryable(self):
        self.client.publish_snapshot(
            {'position_sec': 10, 'is_paused': False}, now=0,
        )
        self.api.find_session = lambda play_session_id=None: None
        self.client._declare_capabilities()
        self.assertFalse(self.client._session_capabilities_declared)

    def test_initial_playing_failure_retries_playing_before_progress(self):
        attempts = []

        def report_playing(**kwargs):
            attempts.append(kwargs)
            if len(attempts) == 1:
                raise TimeoutError('temporary request failure')

        self.api.report_playing = report_playing
        self.assertFalse(self.client.publish_snapshot(
            {'position_sec': 10, 'is_paused': False}, now=0,
        ))
        self.assertIsNone(self.client._last_snapshot)
        self.assertTrue(self.client.publish_snapshot(
            {'position_sec': 10, 'is_paused': False}, now=1,
        ))
        self.assertEqual(len(attempts), 2)
        self.assertTrue(self.client._initial_playing_reported)

    def test_capabilities_retry_is_throttled_on_same_connection(self):
        self.client.publish_snapshot(
            {'position_sec': 10, 'is_paused': False}, now=0,
        )
        self.client._ws = self.ws
        self.api.find_results = [None, {'Id': 'server-session'}]
        now = [0.0]
        self.client._clock = lambda: now[0]

        self.client._declare_capabilities()
        self.assertFalse(self.client._session_capabilities_declared)
        self.assertEqual(self.api.sessions, 1)
        now[0] = 0.5
        self.client._declare_capabilities()
        self.assertEqual(self.api.sessions, 1)

        now[0] = 1.0
        self.client._declare_capabilities()
        self.assertTrue(self.client._session_capabilities_declared)
        self.assertEqual(self.api.sessions, 2)
        self.assertEqual(self.api.capabilities, [('server-session', True)])

    def test_capability_failure_has_bounded_retry_and_sanitized_diagnostics(self):
        class FailingCapabilitiesApi(FakeSessionApi):
            def declare_capabilities(self, session_id=None, full=True):
                self.calls.append(('declare_capabilities', session_id, full))
                raise RuntimeError('token=https://secret.example/path')

        now = [0.0]
        api = FailingCapabilitiesApi()
        client = RemoteControlClient(
            {'server': 'emby', 'remote_control_enabled': True},
            player=self.player, session_api=api, enabled=True,
            clock=lambda: now[0],
        )
        client.publish_snapshot({'position_sec': 10, 'is_paused': False}, now=0)
        client._ws = self.ws
        client._ws_generation = 1
        client._capabilities_generation = 1
        with mock.patch.object(remote_control_client_module.logger, 'info') as info:
            for attempt in range(3):
                now[0] = float(attempt)
                client._declare_capabilities(generation=1)
            now[0] = 3.0
            client._declare_capabilities(generation=1)
        self.assertEqual(
            len([call for call in api.calls if call[0] == 'declare_capabilities']),
            3,
        )
        log_text = ' '.join(
            ' '.join(str(arg) for arg in call.args)
            for call in info.call_args_list
        )
        self.assertIn('attempt=1', log_text)
        self.assertIn('attempt=3', log_text)
        self.assertIn('duration_ms=', log_text)
        self.assertNotIn('secret.example', log_text)

    def test_control_frame_pong_is_matched_and_missing_pong_times_out(self):
        now = [0.0]
        ws = ControlFrameWebSocket()
        client = RemoteControlClient(
            {'server': 'emby', 'remote_control_enabled': True},
            player=self.player, session_api=self.api, enabled=True,
            heartbeat_interval=5, heartbeat_timeout=5,
            clock=lambda: now[0],
        )
        client._ws = ws
        client._ws_generation = 1
        client._ws_started_at = 0.0
        client._control_frame_supported = True
        client._last_heartbeat_at = 0.0

        now[0] = 5.0
        self.assertTrue(client._heartbeat(ws, now[0], generation=1))
        self.assertEqual(len(ws.pings), 1)
        self.assertIsNotNone(client._pending_ping)

        ws.frames.append((remote_control_client_module._WS_OPCODE_PONG, ws.pings[0]))
        self.assertIsNone(client._recv_ws(ws, generation=1))
        self.assertIsNone(client._pending_ping)

        now[0] = 10.0
        self.assertTrue(client._heartbeat(ws, now[0], generation=1))
        self.assertIsNotNone(client._pending_ping)
        now[0] = 15.0
        with self.assertRaises(ConnectionError):
            client._heartbeat(ws, now[0], generation=1)
        self.assertEqual(
            client._error_label(remote_control_client_module._HeartbeatTimeout()),
            'heartbeat_timeout',
        )

    def test_ping_transport_error_is_propagated_and_sanitized(self):
        class PingResetSocket(FakeWebSocket):
            def ping(self, *_args):
                raise ConnectionResetError(10054, 'reset secret')

        ws = PingResetSocket()
        client = RemoteControlClient(
            {'server': 'emby', 'remote_control_enabled': True},
            player=self.player, session_api=self.api, enabled=True,
            heartbeat_interval=1,
        )
        client._ws = ws
        client._ws_generation = 1
        client._last_heartbeat_at = 0.0
        with mock.patch.object(remote_control_client_module.logger, 'info') as info:
            with self.assertRaises(ConnectionResetError) as raised:
                client._heartbeat(ws, 1.0, generation=1)
            client._log_disconnect(raised.exception, ws, 1, now=1.0)
        log_text = ' '.join(
            ' '.join(str(arg) for arg in call.args)
            for call in info.call_args_list
        )
        self.assertIn('error_type=ConnectionResetError', log_text)
        self.assertIn('errno=10054', log_text)
        self.assertIn('error_label=connection_reset', log_text)
        self.assertNotIn('reset secret', log_text)

    def test_recv_data_control_path_does_not_send_duplicate_pong(self):
        ws = ControlFrameWebSocket()
        client = RemoteControlClient(
            {'server': 'emby', 'remote_control_enabled': True},
            player=self.player, session_api=self.api, enabled=True,
        )
        client._ws = ws
        client._ws_generation = 1
        ws.frames.append((remote_control_client_module._WS_OPCODE_PING, b'probe'))
        self.assertIsNone(client._recv_ws(ws, generation=1))
        self.assertEqual(ws.pongs, [])

    def test_recv_only_wrapper_keeps_legacy_ping_fallback(self):
        ws = FakeWebSocket()
        client = RemoteControlClient(
            {'server': 'emby', 'remote_control_enabled': True},
            player=self.player, session_api=self.api, enabled=True,
            heartbeat_interval=1, heartbeat_timeout=1,
        )
        client._ws = ws
        client._ws_generation = 1
        client._last_heartbeat_at = 0.0
        self.assertTrue(client._heartbeat(ws, 1.0, generation=1))
        self.assertIsNone(client._pending_ping)

    def test_close_frame_is_recorded_before_socket_state_is_cleared(self):
        ws = ControlFrameWebSocket()
        client = RemoteControlClient(
            {'server': 'emby', 'remote_control_enabled': True},
            player=self.player, session_api=self.api, enabled=True,
        )
        client._ws = ws
        client._ws_generation = 7
        client._ws_started_at = 1.0
        with mock.patch.object(client, '_clock', return_value=2.0):
            ws.frames.append((
                remote_control_client_module._WS_OPCODE_CLOSE,
                b'\x03\xe8server shutdown token',
            ))
            with self.assertRaises(ConnectionError):
                client._recv_ws(ws, generation=7)
            self.assertEqual(client._last_close_code, 1000)
            reason_hash = client._last_close_reason_hash
            self.assertTrue(reason_hash)
            self.assertNotIn('server shutdown', reason_hash)
            client._close_ws(ws, 7)
        self.assertIsNone(client._ws)
        self.assertTrue(ws.closed)

    def test_stale_generation_cannot_close_new_socket_or_clear_state(self):
        old_ws = ControlFrameWebSocket()
        new_ws = ControlFrameWebSocket()
        client = RemoteControlClient(
            {'server': 'emby', 'remote_control_enabled': True},
            player=self.player, session_api=self.api, enabled=True,
        )
        client._ws = new_ws
        client._ws_generation = 2
        client._ws_started_at = 5.0
        self.assertTrue(client._close_ws(old_ws, 1))
        self.assertIs(client._ws, new_ws)
        self.assertEqual(client.connection_generation, 2)
        self.assertTrue(old_ws.closed)
        self.assertFalse(new_ws.closed)
        self.assertFalse(client._schedule_reconnect(old_ws, 1))
        self.assertIs(client._ws, new_ws)

    def test_stale_generation_cannot_close_reused_socket_object(self):
        ws = ControlFrameWebSocket()
        client = RemoteControlClient(
            {'server': 'emby', 'remote_control_enabled': True},
            player=self.player, session_api=self.api, enabled=True,
        )
        client._ws = ws
        client._ws_generation = 2
        self.assertFalse(client._close_ws(ws, 1))
        self.assertIs(client._ws, ws)
        self.assertEqual(client.connection_generation, 2)
        self.assertFalse(ws.closed)

    def test_current_generation_handles_pause_and_seek_once_after_reconnect(self):
        old_ws = ControlFrameWebSocket()
        new_ws = ControlFrameWebSocket()
        client = RemoteControlClient(
            {'server': 'emby', 'remote_control_enabled': True},
            player=self.player, session_api=self.api, enabled=True,
        )
        client.publish_snapshot({'position_sec': 10, 'is_paused': False}, now=0)
        client._transport_state_required = True
        client._ws = new_ws
        client._ws_generation = 2
        client._close_ws(old_ws, 1)
        pause = json.dumps({
            'MessageType': 'Playstate',
            'Data': json.dumps({'Command': 'Pause'}),
        })
        seek = json.dumps({
            'MessageType': 'Playstate',
            'Data': json.dumps({
                'Command': 'Seek', 'SeekPositionSeconds': 50,
            }),
        })
        self.assertFalse(client._consume_queued_command((pause, old_ws, 1)))
        self.assertTrue(client.handle_message(
            pause, _ws=new_ws, _generation=2,
        ))
        self.assertTrue(client.handle_message(
            seek, _ws=new_ws, _generation=2,
        ))
        self.assertEqual(
            [command for command in self.player.commands
             if command[:2] == ('set_property', 'pause')],
            [('set_property', 'pause', True)],
        )
        self.assertEqual(
            [command for command in self.player.commands if command[0] == 'seek'],
            [('seek', 50.0, 'absolute')],
        )
        self.assertFalse(client.handle_message(
            pause, _ws=old_ws, _generation=1,
        ))
        self.assertFalse(client.handle_message(
            seek, _ws=old_ws, _generation=1,
        ))
        self.assertEqual(
            [command for command in self.player.commands
             if command[:2] == ('set_property', 'pause')],
            [('set_property', 'pause', True)],
        )
        self.assertEqual(
            [command for command in self.player.commands if command[0] == 'seek'],
            [('seek', 50.0, 'absolute')],
        )

    def test_reset_reconnect_keeps_http_progress_reporting_alive(self):
        sockets = []

        class ResetSocket(FakeWebSocket):
            def recv(self):
                raise ConnectionResetError(10054, 'reset secret')

        class StableSocket(FakeWebSocket):
            def recv(self):
                raise socket.timeout()

        def factory(*_args, **_kwargs):
            ws = ResetSocket() if not sockets else StableSocket()
            sockets.append(ws)
            return ws

        client = RemoteControlClient(
            {'server': 'emby', 'remote_control_enabled': True},
            player=self.player, session_api=self.api, enabled=True,
            ws_factory=factory, report_interval=0.1, snapshot_interval=0.05,
            reconnect_min=0.01, reconnect_max=0.02, ws_timeout=0.05,
            heartbeat_interval=100,
        )
        with mock.patch.object(remote_control_client_module.logger, 'info') as info:
            self.assertTrue(client.start())
            deadline = time.monotonic() + 1
            while (
                (len(sockets) < 2 or len(self.api.reports) < 2)
                and time.monotonic() < deadline
            ):
                time.sleep(0.01)
            client.stop(timeout=1)
        log_text = ' '.join(
            ' '.join(str(arg) for arg in call.args)
            for call in info.call_args_list
        )
        self.assertGreaterEqual(len(sockets), 2)
        self.assertGreaterEqual(len(self.api.reports), 2)
        self.assertIn('playing', [report[0] for report in self.api.reports])
        self.assertIn('progress', [report[0] for report in self.api.reports])
        self.assertIn('error_type=ConnectionResetError', log_text)
        self.assertIn('errno=10054', log_text)
        self.assertIn('error_label=connection_reset', log_text)
        self.assertNotIn('reset secret', log_text)
        self.assertNotIn('command=Pause handled=true', log_text)

    def test_half_open_ws_reconnects_while_snapshot_and_report_are_blocked(self):
        sockets = []
        snapshot_started = threading.Event()
        release_snapshot = threading.Event()
        report_started = threading.Event()
        release_report = threading.Event()

        class SlowReportApi(FakeSessionApi):
            def report_playing(self, **kwargs):
                report_started.set()
                release_report.wait(2)
                super().report_playing(**kwargs)

        def blocked_snapshot():
            snapshot_started.set()
            release_snapshot.wait(2)
            return {
                'position_sec': 10.0,
                'is_paused': False,
                'media_title': 'episode.mkv',
            }

        def factory(*_args, **_kwargs):
            ws = ControlFrameWebSocket()
            sockets.append(ws)
            return ws

        api = SlowReportApi()
        client = RemoteControlClient(
            {'server': 'emby', 'remote_control_enabled': True},
            player=self.player, session_api=api, enabled=True,
            ws_factory=factory, heartbeat_interval=0.05,
            heartbeat_timeout=0.05, ws_timeout=0.05,
            reconnect_min=0.01, reconnect_max=0.02, snapshot_interval=0.05,
        )
        client._snapshot = blocked_snapshot
        started_at = time.monotonic()
        started = False
        elapsed = None
        try:
            started = client.start()
            self.assertTrue(started)
            self.assertTrue(snapshot_started.wait(0.5))
            release_snapshot.set()
            self.assertTrue(report_started.wait(0.5))
            reconnect_deadline = started_at + 1.0
            while len(sockets) < 2 and time.monotonic() < reconnect_deadline:
                time.sleep(0.005)
            elapsed = time.monotonic() - started_at
        finally:
            release_snapshot.set()
            release_report.set()
            if started:
                client.stop(timeout=1)
        self.assertGreaterEqual(len(sockets), 2)
        self.assertIsNotNone(elapsed)
        self.assertLess(elapsed, 1.0)
        self.assertTrue(all(ws.closed for ws in sockets))
        self.assertTrue(any(report[0] == 'playing' for report in api.reports))

    def test_started_client_rejects_commands_without_active_socket(self):
        self.client._transport_state_required = True
        with mock.patch.object(remote_control_client_module.logger, 'info') as info:
            self.assertFalse(self.client.handle_message(json.dumps({
                'MessageType': 'Playstate',
                'Data': json.dumps({'Command': 'Pause'}),
            })))
        self.assertFalse(self.player.paused)
        log_text = ' '.join(
            ' '.join(str(arg) for arg in call.args)
            for call in info.call_args_list
        )
        self.assertIn('websocket_unavailable', log_text)

    def test_reconnect_identity_precedes_capability_for_each_generation(self):
        events = []
        sockets = [ControlFrameWebSocket(), ControlFrameWebSocket()]

        api = FakeSessionApi()

        def factory(*_args, **_kwargs):
            return sockets.pop(0)

        client = RemoteControlClient(
            {'server': 'emby', 'remote_control_enabled': True},
            player=self.player, session_api=api, enabled=True,
            ws_factory=factory,
        )
        client.publish_snapshot({'position_sec': 10, 'is_paused': False}, now=0)
        original_send_identity = client._send_identity

        def send_identity(socket, generation=None):
            events.append(('identity', generation))
            return original_send_identity(socket, generation)

        client._send_identity = send_identity
        original_declare_capabilities = api.declare_capabilities

        def declare_capabilities(session_id=None, full=True):
            events.append(('capability', client.connection_generation))
            return original_declare_capabilities(session_id, full)

        api.declare_capabilities = declare_capabilities
        first = client._connect_ws()
        first_generation = client.connection_generation
        client._schedule_reconnect(first, first_generation)
        second = client._connect_ws()
        second_generation = client.connection_generation
        self.assertEqual((first_generation, second_generation), (1, 2))
        self.assertEqual(
            events,
            [
                ('identity', 1), ('capability', 1),
                ('identity', 2), ('capability', 2),
            ],
        )
        self.assertIsNotNone(second)

    def test_playback_rate_is_reported_immediately(self):
        self.client.publish_snapshot(
            {'position_sec': 10, 'is_paused': False, 'playback_rate': 1.0}, now=0,
        )
        self.assertTrue(self.client.publish_snapshot(
            {'position_sec': 10, 'is_paused': False, 'playback_rate': 1.5}, now=1,
        ))
        self.assertEqual(self.api.reports[-1][1]['event_name'], 'PlaybackRateChange')
        self.assertEqual(self.api.reports[-1][1]['playback_rate'], 1.5)

    def test_snapshot_reads_speed_and_defaults_to_one(self):
        self.player.speed = 1.75
        self.assertEqual(get_mpv_snapshot(self.player)['playback_rate'], 1.75)
        self.player.speed = None
        self.assertEqual(get_mpv_snapshot(self.player)['playback_rate'], 1.0)

    def test_reconnects_after_socket_disconnect_and_stops_all_sockets(self):
        sockets = []

        class DisconnectSocket(FakeWebSocket):
            def recv(self):
                raise ConnectionError('closed by server')

        class StableSocket(FakeWebSocket):
            def recv(self):
                raise TimeoutError()

        def factory(*_args, **_kwargs):
            ws = DisconnectSocket() if not sockets else StableSocket()
            sockets.append(ws)
            return ws

        client = RemoteControlClient(
            {'server': 'emby', 'remote_control_enabled': True},
            player=self.player, session_api=self.api, enabled=True,
            ws_factory=factory, reconnect_min=0.01, reconnect_max=0.02,
            ws_timeout=0.05, heartbeat_interval=100,
        )
        self.assertTrue(client.start())
        deadline = time.time() + 1
        while len(sockets) < 2 and time.time() < deadline:
            time.sleep(0.01)
        self.assertGreaterEqual(len(sockets), 2)
        client.stop(timeout=1)
        self.assertIsNone(client.thread)
        self.assertTrue(all(socket.closed for socket in sockets))

    def queue_connection(self):
        self.client._ws = self.ws
        self.client._ws_generation = 1
        self.client._transport_state_required = True
        self.client._last_heartbeat_at = 123.

    def consume_one(self):
        item = self.client._command_queue.get_nowait()
        try:
            return self.client._consume_queued_command(item)
        finally:
            self.client._command_queue.task_done()

    def test_notification_bursts_leave_pause_and_keepalive_available(self):
        self.queue_connection()
        notifications = ('LibraryChanged', 'UserDataChanged', 'Sessions')
        with mock.patch.object(remote_control_client_module, 'logger') as log:
            for count in (32, 150):
                with self.subTest(count=count):
                    self.client._discard_pending_commands()
                    self.client._last_heartbeat_at = 123.
                    self.player.paused = False
                    for n in range(count):
                        message = {'MessageType': notifications[n % 3], 'Data': {'Name': 'PRIVATE'}}
                        self.client._enqueue_ws_message(json.dumps(message), self.ws, 1)
                    pause = {'MessageType': 'Playstate', 'Data': {'Command': 'Pause'}}
                    self.assertTrue(self.client._enqueue_ws_message(pause, self.ws, 1))
                    self.assertTrue(self.client._enqueue_ws_message({'MessageType': 'ForceKeepAlive'}, self.ws, 1))
                    self.assertEqual(0, self.client._last_heartbeat_at)
                    self.assertEqual(1, self.client._command_queue.qsize())
                    self.assertFalse(self.player.paused)
                    self.assertTrue(self.consume_one())
                    self.assertTrue(self.player.paused)
            self.client._enqueue_ws_message({'MessageType': 'PRIVATE'}, self.ws, 1)
            self.assertNotIn('PRIVATE', str(log.mock_calls))

    def test_receive_loop_drains_notifications_and_still_ticks_on_each_frame(self):
        self.queue_connection()
        self.client._clock = lambda: 150.
        busy = [('text', '{"MessageType":"Sessions"}')] * 150 + [
            ('text', '{"MessageType":"ForceKeepAlive"}'),
            ('binary', b'{"MessageType":"Playstate","Data":{"Command":"Pause"}}'),
        ]
        idle = [('ping', b'request'), ('pong', b'reply'), ('text', ''), ('binary', b''), {}, None, socket.timeout()]
        frames = busy + idle
        reads, waits, pings = [], [], []

        def receive(control_frame=False):
            frame = frames[len(reads)]
            reads.append(frame)
            if isinstance(frame, Exception):
                self.client._stop_event.set()
                raise frame
            return frame

        def wait(delay):
            waits.append((len(reads), delay))
            # Bound the test even if a regression leaves the socket in backoff.
            if len(waits) > len(frames):
                self.client._stop_event.set()

        self.ws.recv_data = receive
        self.ws.ping = lambda payload: pings.append(len(reads))
        with mock.patch.object(self.client, '_connect_ws', return_value=self.ws), \
                mock.patch.object(self.client, '_close_ws'), \
                mock.patch.object(self.client._stop_event, 'wait', side_effect=wait), \
                mock.patch.object(self.client, '_heartbeat', wraps=self.client._heartbeat) as heartbeat, \
                mock.patch.object(self.client.realtime_sync, 'on_ws_tick') as tick:
            self.client._run()
        self.assertEqual([(i, .05) for i in range(len(busy) + 1, len(frames) + 1)], waits)
        self.assertEqual([len(busy) - 1], pings)
        self.assertEqual(len(frames), heartbeat.call_count)
        self.assertEqual(len(frames), tick.call_count)
        self.assertEqual(1, self.client._command_queue.qsize())
        self.assertTrue(self.consume_one())
        self.assertTrue(self.player.paused)

    def test_receive_failure_and_reconnect_backoff_keep_their_waits(self):
        self.queue_connection()
        self.client._clock = lambda: 150.
        self.ws.recv = mock.Mock(side_effect=ConnectionResetError())
        waits = []

        def wait(delay):
            waits.append(delay)
            if len(waits) == 2:
                self.client._stop_event.set()

        with mock.patch.object(self.client, '_connect_ws', return_value=self.ws) as connect, \
                mock.patch.object(self.client._stop_event, 'wait', side_effect=wait):
            self.client._run()
        self.assertEqual([.05, .05], waits)
        connect.assert_called_once()
        self.assertTrue(self.ws.closed)
        self.assertEqual(151., self.client._next_connect_at)

    def test_worker_does_not_decode_received_envelopes_a_second_time(self):
        self.queue_connection()
        seek = json.dumps({'messagetype': 'PlayState', 'data': json.dumps({
            'PlayState': {'Command': 'Seek', 'SeekPositionSeconds': 44}})}).encode()
        with mock.patch.object(self.client, '_decode_message', wraps=self.client._decode_message) as decode:
            self.client._enqueue_ws_message(seek, self.ws, 1)
            self.client._enqueue_ws_message('{"MessageType":"ForceKeepAlive"}', self.ws, 1)
            while not self.client._command_queue.empty():
                self.consume_one()
            self.assertEqual(2, decode.call_count)
        self.assertEqual(44, self.player.position)
        self.assertEqual(0, self.client._last_heartbeat_at)

    def test_force_keepalive_does_not_acknowledge_an_outstanding_ping(self):
        self.queue_connection()
        self.client._pending_ping = b'pending'
        self.client._pending_ping_at = 10.
        with mock.patch.object(remote_control_client_module, '_decode_json_object') as parse_data:
            self.assertFalse(self.client._enqueue_ws_message(dict(MessageType='Sessions', Data='[]'), self.ws, 1))
            self.assertTrue(self.client._enqueue_ws_message(dict(MessageType='ForceKeepAlive'), self.ws, 1))
            parse_data.assert_not_called()
        self.assertFalse(self.client._heartbeat(self.ws, 11, generation=1))
        with self.assertRaises(remote_control_client_module._HeartbeatTimeout):
            self.client._heartbeat(self.ws, 10 + self.client.heartbeat_timeout, generation=1)

    def test_command_fifo_remains_bounded_and_keepalive_bypasses_full_queue(self):
        self.queue_connection()
        expected = []
        with mock.patch.object(remote_control_client_module.logger, 'info') as log:
            for n in range(32):
                if n % 2:
                    command = dict(MessageType='GeneralCommand',
                                   Data=dict(Name='DisplayMessage', Arguments={'Text': str(n)}))
                    expected.append(('show-text', str(n)))
                else:
                    command = dict(MessageType='Playstate', Data=dict(Command='Seek', SeekPositionSeconds=n))
                    expected.append(('seek', n))
                self.assertTrue(self.client._enqueue_ws_message(command, self.ws, 1))
            extra = dict(MessageType='Playstate', Data=dict(Command='Pause'))
            self.assertFalse(self.client._enqueue_ws_message(extra, self.ws, 1))
            self.assertIn('command_queue_full', str(log.mock_calls))
            self.assertTrue(self.client._enqueue_ws_message(dict(MessageType='ForceKeepAlive'), self.ws, 1))
            self.assertEqual(0, self.client._last_heartbeat_at)
            self.assertEqual(32, self.client._command_queue.qsize())
            for _ in range(32):
                self.assertTrue(self.consume_one())
        self.assertEqual(expected, [c[:2] for c in self.player.commands if c[0] in ('seek', 'show-text')])
        self.assertFalse(self.player.paused)

    def test_queued_command_rechecks_current_generation_and_play_session(self):
        self.queue_connection()
        pause = dict(MessageType='Playstate', Data=dict(Command='Pause', PlaySessionId='session'))
        display = dict(MessageType='GeneralCommand', Data=dict(Name='DisplayMessage', Text='PRIVATE',
                                                                PlaySessionId='session'))
        with mock.patch.object(remote_control_client_module.logger, 'info') as log:
            self.assertTrue(self.client._enqueue_ws_message(pause, self.ws, 1))
            self.assertTrue(self.client._enqueue_ws_message(display, self.ws, 1))
            self.api.play_session_id = 'PRIVATE'
            self.assertFalse(self.consume_one())
            self.assertFalse(self.consume_one())
            self.api.play_session_id = 'session'
            self.assertTrue(self.client._enqueue_ws_message(pause, self.ws, 1))
            self.client._ws_generation = 2
            self.assertFalse(self.consume_one())
            self.assertFalse(self.client._enqueue_ws_message(dict(MessageType='ForceKeepAlive'), self.ws, 1))
            self.assertIn('play_session_mismatch', str(log.mock_calls))
            self.assertIn('stale_websocket_generation', str(log.mock_calls))
            self.assertNotIn('PRIVATE', str(log.mock_calls))
        self.assertEqual(123., self.client._last_heartbeat_at)
        self.assertEqual([], self.player.commands)

    def test_legacy_queue_item_and_aliases_keep_original_wrapper_depth(self):
        self.queue_connection()
        pause = dict(MessageType='Playstate', Data=dict(Command='Pause'))
        self.assertTrue(self.client._consume_queued_command((json.dumps(pause), self.ws, 1)))
        self.assertTrue(self.client.handle_ws_message(dict(MessageType='Playstate', Data=dict(Command='Unpause'))))
        nested = dict(MessageType='Playstate', Data=dict(Playstate=pause))
        self.assertFalse(self.client.process_message(nested))
        self.assertFalse(self.client.handle_message(('Playstate', pause['Data'], self.ws, 1)))
        self.assertTrue(self.client._enqueue_ws_message(nested, self.ws, 1))
        self.assertFalse(self.consume_one())
        self.assertFalse(self.player.paused)

    def test_queued_realtime_targets_still_coalesce_before_mpv_control(self):
        self._start_realtime(False)
        self.player.commands.clear()
        for revision, position in ((2, 22000), (3, 33000)):
            target = dict(Version=2, InviteId='i', RoomId='r', Epoch='g', Rev=revision, MediaRev=1,
                          ItemId=self.api.item_id, MediaSourceId=self.api.media_source_id,
                          Intent='pause', AnchorMs=position, AnchorServerMs=0)
            self.assertTrue(self.client._enqueue_ws_message(
                dict(MessageType='WatchTogetherV2Target', Data=target), self.ws, 1))
        self.assertTrue(self.client._command_queue.empty())
        self.assertEqual([], self.player.commands)
        self.client.realtime_sync.pump()
        self.assertEqual([('seek', 33., 'absolute+exact')], [c for c in self.player.commands if c[0] == 'seek'])

    def test_ws_command_queue_uses_command_worker_and_reports_confirmed_pause(self):
        pause_message = json.dumps({
            'MessageType': 'Playstate',
            'Data': json.dumps({'Command': 'Pause'}),
        })

        class CommandSocket(FakeWebSocket):
            def __init__(self):
                super().__init__()
                self.messages = [pause_message]

            def recv(self):
                if self.messages:
                    return self.messages.pop(0)
                raise socket.timeout()

        class RecordingPausePlayer(DelayedPausePlayer):
            def __init__(self):
                super().__init__(pause_apply_after_reads=2)
                self.pause_command_threads = []

            def command(self, *args):
                if args[:2] == ('set_property', 'pause'):
                    self.pause_command_threads.append(threading.current_thread().name)
                return super().command(*args)

        player = RecordingPausePlayer()
        api = FakeSessionApi()
        ws = CommandSocket()
        client = RemoteControlClient(
            {'server': 'emby', 'remote_control_enabled': True},
            player=player, session_api=api, enabled=True,
            ws_factory=lambda *_args, **_kwargs: ws,
            heartbeat_interval=100, snapshot_interval=0.05,
        )
        try:
            self.assertTrue(client.start())
            deadline = time.monotonic() + 1
            while (
                (not player.pause_command_threads or not player.paused)
                and time.monotonic() < deadline
            ):
                time.sleep(0.005)
            self.assertEqual(player.pause_command_threads, ['emby-remote-command'])
            self.assertTrue(player.paused)
            self.assertTrue(any(report[0] == 'progress' for report in api.reports))
        finally:
            client.stop(timeout=1)

    def test_missing_websocket_dependency_degrades_without_thread(self):
        client = RemoteControlClient(
            {'server': 'emby', 'remote_control_enabled': True},
            player=self.player, session_api=self.api, enabled=True,
        )
        try:
            with mock.patch.dict(sys.modules, {'websocket': None}), mock.patch.object(
                remote_control_client_module,
                '_BUILTIN_WEBSOCKET_FILENAME',
                'websocket-client-test-wheel-is-missing.whl',
            ):
                self.assertFalse(client.start())
            self.assertIsNone(client.thread)
        finally:
            sys.modules.pop('websocket', None)

    def test_bundled_websocket_wheel_metadata_and_hash(self):
        wheel_path = ROOT / 'third_party' / 'websocket_client-1.8.0-py3-none-any.whl'
        self.assertTrue(wheel_path.is_file())
        digest = hashlib.sha256(wheel_path.read_bytes()).hexdigest()
        self.assertEqual(digest, remote_control_client_module._BUILTIN_WEBSOCKET_SHA256)
        with ZipFile(wheel_path) as wheel:
            names = set(wheel.namelist())
            self.assertIn('websocket/__init__.py', names)
            metadata = wheel.read('websocket_client-1.8.0.dist-info/METADATA').decode(
                'utf-8'
            )
            self.assertIn('Version: 1.8.0', metadata)
            self.assertIn('License: Apache-2.0', metadata)
            self.assertIn('websocket_client-1.8.0.dist-info/LICENSE', names)

    def _start_realtime(self, primary):
        self.client._ws = self.ws
        self.client._ws_generation = 1
        self.client.realtime_sync.on_ws_connected(ws=self.ws, generation=1)
        _bind_realtime(self.client, primary)
        self.ws.sent.clear()

    def test_switch_announces_paused_position_even_if_http_needs_retry(self):
        self._start_realtime(True)
        self.client.episodes_by_title = {'new': {'item_id': '2', 'media_source_id': 'src-2'}}
        self.client.publish_snapshot({'position_sec': 31, 'is_paused': False, 'media_title': 'old'})
        snap = {'position_sec': 52, 'is_paused': True, 'media_title': 'new'}
        with mock.patch.object(self.api, 'report_playing', side_effect=RuntimeError('offline')):
            self.assertFalse(self.client.publish_snapshot(snap))
        self.assertTrue(self.client.publish_snapshot(snap))
        self.assertEqual(len(self.ws.sent), 1)
        self.assertEqual(self.ws.sent[0]['MessageType'], 'WatchTogetherV2Intent')
        data = json.loads(self.ws.sent[0]['Data'])
        self.assertEqual((data['action'], data['itemId'], data['mediaSourceId'], data['positionMs'], data['paused']),
                         ('select', '2', 'src-2', 52000, True))
        self.assertEqual(self.api.reports[-1][0], 'playing')
        self.assertEqual([('switch_playback_item', '2', 'src-2')], self.api.calls)

    def test_realtime_local_snapshot_emits_before_synchronous_http_progress(self):
        self._start_realtime(True)
        self.client.publish_snapshot({'position_sec': 10.0, 'is_paused': False, 'media_title': self.player.media_title})
        self.client.publish_snapshot({'position_sec': 10.2, 'is_paused': False, 'media_title': self.player.media_title}, now=1.2)
        self.ws.sent.clear()
        order = []

        orig_send = self.ws.send
        orig_report = self.api.report_progress

        def record_ws(payload):
            order.append('ws')
            return orig_send(payload)

        def record_http(**kwargs):
            order.append('http')
            return orig_report(**kwargs)

        self.ws.send = record_ws
        self.api.report_progress = record_http
        self.client.publish_snapshot({'position_sec': 80.0, 'is_paused': False, 'media_title': self.player.media_title}, now=1.4)
        self.assertEqual(order, ['ws', 'http'])

    def _switch_fixture(self, *, append=False, loaded=True):
        self.client._single_playback = False
        self.client.episodes_by_title = {
            'other': {'item_id': '2', 'media_source_id': 's1', 'media_path': 'other.mkv'},
            'match': {'item_id': '2', 'media_source_id': 's2', 'media_path': 'target.mkv'},
        }
        rows = [{'filename': 'first.mkv'}, {'filename': 'other.mkv'}]
        self.player.mpv_playlist_titles = ['first', 'other']
        if not append:
            rows.append({'filename': 'target.mkv'})
            self.player.mpv_playlist_titles.append('match')
        props = {'playlist-current-pos': 0, 'path': 'first.mkv', 'media-title': 'first'}
        original = self.player.command

        def command(*args):
            if args == ('get_property', 'playlist'):
                return list(rows)
            if args == ('get_property', 'command-list'):
                return [{'name': 'loadfile', 'args': [{'name': 'index'}]}]
            if args[0] == 'loadfile':
                rows.append({'filename': args[1]})
            if args[:2] == ('set_property', 'playlist-pos'):
                props['playlist-current-pos'] = args[2]
                if loaded:
                    props.update({'path': rows[args[2]]['filename'], 'media-title': 'match'})
            if args[0] == 'get_property' and args[1] in props:
                return props[args[1]]
            return original(*args)

        self.player.command = command
        self._start_realtime(False)
        return {'MessageType': 'WatchTogetherV2Target', 'Data': {
            'Version': 2, 'InviteId': 'i', 'Epoch': 'g', 'RoomId': 'r', 'Rev': 2, 'MediaRev': 2,
            'ItemId': '2', 'MediaSourceId': 's2', 'AnchorMs': 52000, 'AnchorServerMs': 0,
            'Intent': 'pause', 'Hold': 'loading', 'IsPrimary': False,
        }}

    def test_remote_switch_exact_source_keeps_queue_and_confirms_loaded_state(self):
        self.assertTrue(self.client.handle_message(self._switch_fixture()))
        self.assertIn(('set_property', 'playlist-pos', 2), self.player.commands)
        self.assertFalse(any(c[0] == 'loadfile' for c in self.player.commands))
        self.assertEqual(self.ws.sent[-1]['MessageType'], 'WatchTogetherV2Report')
        report = json.loads(self.ws.sent[-1]['Data'])
        self.assertEqual((report['mediaSourceId'], report['positionMs'], report['paused'], report['appliedRev']),
                         ('s2', 52000, True, 2))
        self.assertTrue(self.client._report_snapshot())
        self.assertEqual((self.api.item_id, self.api.media_source_id), ('2', 's2'))
        self.assertEqual(self.api.reports[-1][0], 'playing')
        self.assertEqual([('switch_playback_item', '2', 's2')], self.api.calls)
        self.assertFalse(any(f['MessageType'] == 'WatchTogetherV2Intent' for f in self.ws.sent))

    def test_older_sample_cannot_reverse_a_committed_remote_switch(self):
        target = self._switch_fixture()
        self.client.episodes_by_title['first'] = {'item_id': 'item-1', 'media_source_id': 'source-1'}
        old = self.client._snapshot()
        self.assertTrue(self.client.handle_message(target))
        self.assertFalse(self.client.publish_snapshot(old, force=True))
        self.assertTrue(self.client._report_snapshot())
        self.assertEqual(('2', 's2'), (self.api.item_id, self.api.media_source_id))
        self.assertEqual([('switch_playback_item', '2', 's2')], self.api.calls)
        self.assertFalse(any(f['MessageType'] == 'WatchTogetherV2Intent' for f in self.ws.sent))

    def test_independent_ipc_reads_do_not_supersede_a_report_or_its_retry(self):
        self.client.episodes_by_title = {'EP2': {'item_id': 'item-2', 'media_source_id': 'source-2'}}
        self.player.media_title = 'EP2'
        snap = self.client._snapshot()
        self.client._snapshot()
        with mock.patch.object(self.api, 'report_playing', side_effect=TimeoutError) as report:
            self.assertFalse(self.client.publish_snapshot(snap))
            report.assert_called_once()
        self.client._snapshot()
        self.assertTrue(self.client.publish_snapshot(snap))
        self.assertEqual([('switch_playback_item', 'item-2', 'source-2')], self.api.calls)
        self.assertEqual('playing', self.api.reports[-1][0])

    def test_remote_switch_appends_outside_window_without_replacing_queue(self):
        self.assertTrue(self.client.handle_message(self._switch_fixture(append=True)))
        loads = [cmd for cmd in self.player.commands if cmd[0] == 'loadfile']
        self.assertEqual(len(loads), 1)
        self.assertEqual(loads[0][1:4], ('target.mkv', 'append', '-1'))
        self.assertEqual(self.player.mpv_playlist_titles, ['first', 'other', 'match'])

    def _deferred_switch(self):
        message = self._switch_fixture(append=True)
        row = self.client.episodes_by_title['match']
        row.update(media_path='', stream_url='https://rewritten.test/2', play_session_id='session',
                   use_strm_local_path=True, strm_cd2_local_path='X:/mapped/2.mkv',
                   _cd2_fallback_url='https://origin.test/2', use_strm_cd2_url=False)
        return message, row

    def test_remote_switch_registers_selected_deferred_source_only_once(self):
        message, row = self._deferred_switch()
        target = 'http://127.0.0.1:58000/cd2/selected'
        with mock.patch('utils.data_parser.maybe_register_strm_cd2_url', return_value=target) as register:
            self.assertIsNone(self.client._resolve_switch_episode('2', ''))
            register.assert_not_called()
            self.assertTrue(self.client.handle_message(message))
            self.assertEqual((target, True), (row['media_path'], row['use_strm_cd2_url']))
            self.assertEqual('other.mkv', self.client.episodes_by_title['other']['media_path'])
            again = self.client._resolve_switch_episode('2', 's2')
            self.assertEqual((2, target), self.client._queue_switch_episode(again))
            register.assert_called_once_with('X:/mapped/2.mkv', fallback_url='https://origin.test/2')
        self.assertEqual([target], [cmd[1] for cmd in self.player.commands if cmd[0] == 'loadfile'])
        self.assertEqual(('2', 's2'), (self.api.item_id, self.api.media_source_id))

    def test_late_or_replaced_deferred_selection_never_registers_or_appends(self):
        for change in ('superseded', 'source', 'playback'):
            with self.subTest(change=change):
                self._deferred_switch()
                original = self.player.command
                active = [True]

                def read(*args):
                    if args == ('get_property', 'playlist'):
                        if change == 'superseded':
                            active[0] = False
                        else:
                            field = 'media_source_id' if change == 'source' else 'play_session_id'
                            self.client.episodes_by_title['match'][field] = 'different'
                    return original(*args)

                with mock.patch.object(self.player, 'command', side_effect=read), \
                        mock.patch('utils.data_parser.maybe_register_strm_cd2_url') as register:
                    self.assertFalse(self.client._handle_remote_switch_item(
                        item_id='2', media_source_id='s2', start_position_ms=0, is_paused=True,
                        valid=lambda: True, latest=lambda: active[0]))
                    register.assert_not_called()
                self.assertFalse(any(cmd[0] == 'loadfile' for cmd in self.player.commands))

    def test_switch_resolves_requested_source_only_and_preserves_server_prefix(self):
        from urllib.parse import parse_qs, urlsplit

        self.api.http_base_url = 'https://example.test/media/emby'
        self.api.api_key = 'fixture'
        self.api.user_id = 'viewer'
        self.api._request = mock.Mock(return_value={'MediaSources': [
            {'Id': 's1', 'Container': 'mp4'}, {'Id': 's2', 'Container': 'mkv', 'RunTimeTicks': 600000000},
        ]})
        self.assertIsNone(self.client._resolve_switch_episode('ep', 'missing'))
        self.assertIsNone(self.client._resolve_switch_episode('ep', ''))
        row = self.client._resolve_switch_episode('ep', 's2')
        url = urlsplit(row['media_path'])
        self.assertEqual(url.path, '/media/emby/videos/ep/stream.mkv')
        self.assertEqual(parse_qs(url.query)['MediaSourceId'], ['s2'])
        self.assertEqual(row['total_sec'], 60)
        self.api._request.assert_called_with('Items/ep/PlaybackInfo',
                                             params={'IsPlayback': 'false', 'UserId': 'viewer'}, timeout=5)

    def test_switch_does_not_announce_unloaded_or_missing_source(self):
        message = self._switch_fixture(loaded=False)
        clock = mock.Mock()
        clock.monotonic.side_effect = [100, 101, 126]
        with mock.patch('utils.remote_control_client.time', clock):
            self.assertFalse(self.client.handle_message(message))
        self.assertEqual(self.api.item_id, 'item-1')
        self.assertFalse(any(json.loads(f['Data']).get('itemId') == '2' for f in self.ws.sent))
        self.assertEqual(json.loads(self.ws.sent[-1]['Data'])['phase'], 'failed')
        self.assertIsNone(self.client._resolve_switch_episode('2', 'unavailable'))

    def test_first_sample_already_on_next_episode_uses_verified_identity(self):
        payloads = []

        def capture(url, **kwargs):
            payloads.append(kwargs['_json'])
            return {}

        api = EmbySessionApi({'scheme': 'http', 'netloc': 'media.test', 'item_id': '1',
                              'media_source_id': 's1', 'play_session_id': 'session'}, request_func=capture)
        client = RemoteControlClient(session_api=api, player=self.player, episodes_by_title={
            'EP1': {'item_id': '1', 'media_source_id': 's1', 'is_start_file': True},
            'EP2': {'item_id': '2', 'media_source_id': 's2'},
        })
        self.assertTrue(client.publish_snapshot({'position_sec': 0, 'media_title': 'EP2'}, now=0))
        self.assertTrue(client.publish_snapshot({'position_sec': 10, 'media_title': 'EP2'}, now=10))
        self.assertEqual([('2', 's2', 'session')] * 2,
                         [(p['ItemId'], p['MediaSourceId'], p['PlaySessionId']) for p in payloads])
        self.assertEqual(('2', 's2'), (client.realtime_sync.item_id, client.realtime_sync.media_source_id))

    def test_retry_after_failed_start_rechecks_title_and_announces_before_http(self):
        self.player.media_title = 'EP1'
        self.client.episodes_by_title = {'EP2': {'item_id': 'item-2', 'media_source_id': 'source-2'}}
        self._start_realtime(True)
        with mock.patch.object(self.api, 'report_playing', side_effect=TimeoutError):
            self.assertFalse(self.client._report_snapshot())
        observed = []

        def playing(**kwargs):
            observed.append((self.api.item_id, self.api.media_source_id, len(self.ws.sent)))

        self.api.report_playing = playing
        self.player.media_title = 'EP2'
        self.assertTrue(self.client._report_snapshot())
        self.assertEqual([('item-2', 'source-2', 1)], observed)
        self.assertEqual('select', json.loads(self.ws.sent[0]['Data'])['action'])
        self.assertTrue(self.client._initial_playing_reported)

    def test_startup_source_alias_preserves_session_and_control_identity(self):
        self.client.episodes_by_title = {
            'primary': {'item_id': 'variant', 'media_source_id': 'source-1', 'is_start_file': True},
        }
        snap = {'media_title': 'primary', 'position_sec': 2}
        self.assertTrue(self.client.publish_snapshot(snap))
        self.assertEqual([], self.api.calls)
        self.assertEqual(('item-1', 'source-1'), (self.api.item_id, self.api.media_source_id))
        self.assertEqual('item-1', self.client.realtime_sync.item_id)
        self.assertTrue(self.client._snapshot_matches_current_media(snap))

    def test_same_item_different_source_switches_before_initial_playing(self):
        self.client.episodes_by_title = {'variant': {'item_id': 'item-1', 'media_source_id': 'source-2'}}
        snap = {'media_title': 'variant', 'position_sec': 1}
        self.assertFalse(self.client._snapshot_matches_current_media(snap))
        self.assertTrue(self.client.publish_snapshot(snap))
        self.assertEqual([('switch_playback_item', 'item-1', 'source-2')], self.api.calls)
        self.assertEqual('source-2', self.client.realtime_sync.media_source_id)
        self.assertTrue(self.client._snapshot_matches_current_media(snap))

    def test_incomplete_cross_episode_mapping_cannot_mix_item_and_old_source(self):
        self.client.episodes_by_title = {'EP2': {'item_id': 'item-2'}, 'EP3': {'media_source_id': 'source-3'}}
        self.assertFalse(self.client.publish_snapshot({'position_sec': 0, 'media_title': 'EP2'}))
        self.assertTrue(self.client.publish_snapshot({'position_sec': 10, 'media_title': 'EP1'}))
        for title in ('EP2', 'EP3'):
            self.assertFalse(self.client.publish_snapshot({'position_sec': 0, 'media_title': title}, force=True))
        self.assertEqual([('playing', 10)], [(name, p['position_sec']) for name, p in self.api.reports])
        self.assertEqual([], self.api.calls)
        self.assertEqual(('item-1', 'source-1'), (self.api.item_id, self.api.media_source_id))

    def test_episode_change_uses_one_playing_and_resets_progress_baseline(self):
        for position, paused, speed, force in ((0, False, 1., False), (10.2, False, 1., False), (1, True, 1.5, True)):
            with self.subTest(position=position, paused=paused):
                api = FakeSessionApi()
                client = RemoteControlClient(session_api=api, player=self.player, episodes_by_title={
                    'EP2': {'item_id': 'item-2', 'media_source_id': 'source-2'},
                })
                self.assertTrue(client.publish_snapshot({'position_sec': 10, 'media_title': 'EP1'}, now=0))
                snap = dict(position_sec=position, is_paused=paused, playback_rate=speed, media_title='EP2')
                self.assertTrue(client.publish_snapshot(snap, force=force, now=.2))
                self.assertEqual(['playing', 'playing'], [kind for kind, _ in api.reports])
                self.assertEqual(dict(position_sec=position, is_paused=paused, playback_rate=speed,
                                      event_name='TimeUpdate'), api.reports[-1][1])
                self.assertFalse(client.publish_snapshot(snap, now=.4))
                self.assertTrue(client.publish_snapshot(snap, force=True, now=.6))
                self.assertEqual('progress', api.reports[-1][0])

    def test_media_title_change_switches_reported_item(self):
        client = RemoteControlClient(
            {'server': 'emby', 'remote_control_enabled': True},
            player=self.player, session_api=self.api, enabled=True,
            episodes_by_title={
                'EP1': {'item_id': 'item-1', 'media_source_id': 'source-1'},
                'EP2': {'item_id': 'item-2', 'media_source_id': 'source-2'},
            },
        )
        self.assertTrue(client.publish_snapshot(
            {'position_sec': 10, 'is_paused': False, 'media_title': 'EP1'}, now=0))
        self.assertEqual(self.api.reports[-1][0], 'playing')

        self.assertTrue(client.publish_snapshot(
            {'position_sec': 12, 'is_paused': False, 'media_title': 'EP2'}, now=11))
        self.assertIn(('switch_playback_item', 'item-2', 'source-2'), self.api.calls)
        self.assertEqual(self.api.item_id, 'item-2')
        self.assertEqual(self.api.media_source_id, 'source-2')
        self.assertEqual(['playing', 'playing'], [report[0] for report in self.api.reports])

        # Progress reports after the switch keep using the new item.
        self.assertTrue(client.publish_snapshot(
            {'position_sec': 13, 'is_paused': False, 'media_title': 'EP2'}, now=22))
        self.assertEqual(self.api.reports[-1][0], 'progress')
        self.assertEqual(self.api.item_id, 'item-2')

    def test_unknown_media_title_does_not_switch(self):
        client = RemoteControlClient(
            {'server': 'emby', 'remote_control_enabled': True},
            player=self.player, session_api=self.api, enabled=True,
            episodes_by_title={'EP1': {'item_id': 'item-1', 'media_source_id': 'source-1'}},
        )
        self.assertTrue(client.publish_snapshot(
            {'position_sec': 10, 'is_paused': False, 'media_title': 'EP1'}, now=0))
        self.assertTrue(client.publish_snapshot(
            {'position_sec': 12, 'is_paused': False, 'media_title': 'EP9'}, now=11))
        self.assertEqual(self.api.reports[-1][0], 'progress')
        self.assertNotIn(('switch_playback_item', 'item-9', 'source-9'), self.api.calls)
        self.assertEqual(self.api.item_id, 'item-1')

    def test_switch_playback_item_updates_payload_item(self):
        requests = []

        def request(url, **kwargs):
            requests.append((url, kwargs))
            return {'SessionId': 'server-session'}

        api = EmbySessionApi({
            'scheme': 'http', 'netloc': 'media.test', 'api_key': 'token',
            'user_id': 'user-1', 'play_session_id': 'session',
            'item_id': 'item-1', 'media_source_id': 'source-1',
        }, request_func=request)
        api.switch_playback_item(item_id='item-2', media_source_id='source-2')
        api.report_progress(position_sec=5)
        payload = requests[-1][1]['_json']
        self.assertEqual(payload['ItemId'], 'item-2')
        self.assertEqual(payload['MediaSourceId'], 'source-2')
        self.assertEqual(payload['PlaySessionId'], 'session')

    def test_bundled_websocket_fallback_in_isolated_subprocess(self):
        script = "\n".join((
            'import sys',
            f"sys.path.insert(0, {str(ROOT)!r})",
            'import importlib',
            "sys.modules['websocket'] = None",
            'from utils.remote_control_client import RemoteControlClient',
            "client = RemoteControlClient({'server': 'emby'}, player=object(), session_api=object(), enabled=True)",
            'factory = client._load_websocket_factory()',
            "module = importlib.import_module('websocket')",
            "assert callable(factory)",
            "assert factory is module.create_connection",
            "assert module.__version__ == '1.8.0'",
        ))
        result = subprocess.run(
            [sys.executable, '-c', script],
            cwd=str(ROOT),
        )
        self.assertEqual(result.returncode, 0)

    def test_bundled_websocket_hash_mismatch_degrades_without_thread(self):
        client = RemoteControlClient(
            {'server': 'emby', 'remote_control_enabled': True},
            player=self.player, session_api=self.api, enabled=True,
        )
        try:
            with mock.patch.dict(sys.modules, {'websocket': None}), mock.patch.object(
                remote_control_client_module,
                '_BUILTIN_WEBSOCKET_SHA256',
                '0' * 64,
            ):
                self.assertFalse(client.start())
            self.assertIsNone(client.thread)
        finally:
            sys.modules.pop('websocket', None)

    def test_bundled_websocket_import_failure_cleans_up_path_and_modules(self):
        client = RemoteControlClient(
            {'server': 'emby', 'remote_control_enabled': True},
            player=self.player, session_api=self.api, enabled=True,
        )
        wheel_entry = str(
            ROOT / 'third_party' / 'websocket_client-1.8.0-py3-none-any.whl'
        )
        try:
            with mock.patch.dict(sys.modules, {'websocket': None}), mock.patch.object(
                remote_control_client_module.importlib,
                'import_module',
                side_effect=ImportError('simulated wheel import failure'),
            ):
                self.assertFalse(client.start())
            self.assertIsNone(client.thread)
            self.assertNotIn(wheel_entry, sys.path)
            self.assertNotIn('websocket', sys.modules)
        finally:
            sys.modules.pop('websocket', None)

    def test_system_websocket_module_is_preferred(self):
        fake = types.ModuleType('websocket')

        def fake_factory(*_args, **_kwargs):
            return None

        fake.create_connection = fake_factory
        wheel_entry = str(
            ROOT / 'third_party' / 'websocket_client-1.8.0-py3-none-any.whl'
        )
        before = list(sys.path)
        with mock.patch.dict(sys.modules, {'websocket': fake}):
            client = RemoteControlClient(
                {'server': 'emby', 'remote_control_enabled': True},
                player=self.player, session_api=self.api, enabled=True,
            )
            self.assertIs(client._load_websocket_factory(), fake.create_connection)
        self.assertEqual(sys.path, before)
        self.assertNotIn(wheel_entry, sys.path)

    def test_normal_progress_does_not_look_like_a_seek(self):
        self.client.publish_snapshot({'position_sec': 10, 'is_paused': False}, now=0)
        self.assertFalse(self.client.publish_snapshot(
            {'position_sec': 11, 'is_paused': False}, now=1,
        ))
        self.assertFalse(self.client.publish_snapshot(
            {'position_sec': 12, 'is_paused': False}, now=2,
        ))
        self.assertTrue(self.client.publish_snapshot(
            {'position_sec': 20, 'is_paused': False}, now=10,
        ))
        self.assertEqual(self.api.reports[-1][1]['event_name'], 'TimeUpdate')

    def test_delayed_samples_preserve_periodic_reporting_at_rate_or_during_stalls(self):
        for rate, buffering, position in ((2, False, 18), (.25, False, 11), (1, True, 10),
                                          (1, False, 10), (1, False, 10.25)):
            with self.subTest(rate=rate, buffering=buffering, position=position):
                api = FakeSessionApi()
                client = RemoteControlClient(session_api=api, player=self.player, report_interval=10)
                snap = dict(position_sec=10, playback_rate=rate, is_buffering=buffering)
                self.assertTrue(client.publish_snapshot(snap, now=0))
                snap['position_sec'] = position
                self.assertFalse(client.publish_snapshot(snap, now=4))
                self.assertFalse(client.publish_snapshot(snap, now=9.99))
                self.assertTrue(client.publish_snapshot(snap, now=10))
                self.assertEqual(['playing', 'progress'], [k for k, _ in api.reports])

    def test_seek_threshold_uses_elapsed_playback_and_requires_real_reverse_motion(self):
        snap = dict(position_sec=10, playback_rate=1.5)
        self.client.publish_snapshot(snap, now=0)
        self.assertFalse(self.client.publish_snapshot(dict(snap, position_sec=13), now=4))
        self.assertTrue(self.client.publish_snapshot(dict(snap, position_sec=19), now=6))
        self.assertTrue(self.client.publish_snapshot(dict(snap, position_sec=17.5), now=7))
        self.assertEqual([19, 17.5], [p['position_sec'] for k, p in self.api.reports if k == 'progress'])

    def test_buffered_clock_stays_frozen_for_real_seek_detection(self):
        snap = dict(position_sec=10, is_buffering=True)
        self.client.publish_snapshot(snap, now=0)
        self.assertTrue(self.client.publish_snapshot(dict(snap, position_sec=13), now=4))
        self.assertTrue(self.client.publish_snapshot(snap, now=5))
        self.assertEqual([13, 10], [p['position_sec'] for k, p in self.api.reports if k == 'progress'])

    def test_concurrent_snapshot_reports_serialize_state_and_order(self):
        entered = threading.Event()
        release = threading.Event()

        class BlockingProgressApi(FakeSessionApi):
            def __init__(self):
                super().__init__()
                self.block_once = True

            def report_progress(self, **kwargs):
                if self.block_once:
                    self.block_once = False
                    entered.set()
                    release.wait(1)
                return super().report_progress(**kwargs)

        api = BlockingProgressApi()
        client = RemoteControlClient(
            {'server': 'emby', 'remote_control_enabled': True},
            player=self.player, session_api=api, enabled=True,
        )
        client.publish_snapshot({'position_sec': 10, 'is_paused': False}, now=0)
        errors = []

        def publish(snapshot, now):
            try:
                client.publish_snapshot(snapshot, now=now)
            except Exception as exc:
                errors.append(exc)

        first = threading.Thread(
            target=publish,
            args=({'position_sec': 20, 'is_paused': False}, 10),
        )
        second = threading.Thread(
            target=publish,
            args=({'position_sec': 30, 'is_paused': False}, 20),
        )
        first.start()
        self.assertTrue(entered.wait(0.5))
        second.start()
        release.set()
        first.join(timeout=1)
        second.join(timeout=1)
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(
            [report[1]['position_sec'] for report in api.reports if report[0] == 'progress'],
            [20.0, 30.0],
        )
        self.assertEqual(client._last_position, 30.0)

    def test_websocket_lifecycle_and_identity(self):
        self.assertTrue(self.client.start())
        deadline = time.time() + 1
        while not self.ws.sent and time.time() < deadline:
            time.sleep(0.01)
        self.assertTrue(self.ws.sent)
        self.assertEqual(self.ws.sent[0]['MessageType'], 'Identity')
        self.client.stop()
        self.assertFalse(self.client.thread)
        self.assertFalse(self.client.report_thread)
        self.assertFalse(self.client.command_thread)
        self.assertTrue(self.ws.closed)
        self.assertEqual(
            len([report for report in self.api.reports if report[0] == 'stopped']),
            1,
        )

    def test_missing_player_or_disabled_is_safe(self):
        disabled = RemoteControlClient(
            {'server': 'emby', 'remote_control_enabled': False},
            player=self.player, session_api=self.api,
        )
        self.assertFalse(disabled.start())
        self.assertFalse(RemoteControlClient(
            {'server': 'emby', 'remote_control_enabled': True},
            player=None, session_api=self.api, enabled=True,
        ).start())

    def test_remote_control_starts_when_room_sync_is_disabled(self):
        client = RemoteControlClient(
            {
                'server': 'emby',
                'remote_control_enabled': False,
                'remote_control_enabled': True,
            },
            player=self.player, session_api=self.api, enabled=None,
            ws_factory=lambda *args, **kwargs: self.ws,
            heartbeat_interval=100,
        )
        self.assertTrue(client.start())
        deadline = time.time() + 1
        while not self.ws.sent and time.time() < deadline:
            time.sleep(0.01)
        self.assertTrue(self.ws.sent)
        client.stop(timeout=1)

    def test_remote_control_explicitly_disabled_does_not_start(self):
        client = RemoteControlClient(
            {
                'server': 'emby',
                'remote_control_enabled': True,
                'remote_control_enabled': False,
            },
            player=self.player, session_api=self.api, enabled=None,
            ws_factory=lambda *args, **kwargs: self.ws,
        )
        self.assertFalse(client.start())
        self.assertIsNone(client.thread)

    def test_player_manager_reuses_and_serialises_remote_client_lifecycle(self):
        manager = PrefetchManager(
            data={
                'server': 'emby', 'scheme': 'https', 'netloc': 'media.test',
                'api_key': 'token', 'user_id': 'user',
            }
        )
        manager.player_kwargs = {'mpv': self.player}
        fake_client = mock.Mock()
        fake_client.start.return_value = True
        with mock.patch('utils.player_manager.RemoteControlClient', return_value=fake_client) as factory:
            manager.start_realtime_playing_feedback()
            manager.start_realtime_playing_feedback()
            self.assertEqual(factory.call_count, 1)
            self.assertIs(manager.remote_control_client, fake_client)
            self.assertIs(manager.remote_control_client, fake_client)
            manager.stop_realtime_playing_feedback()
            self.assertEqual(fake_client.stop.call_count, 1)
            self.assertIsNone(manager.remote_control_client)

    def test_pong_during_auto_episode_switch_does_not_emit_old_item_seek_before_switch_item(self):
        now = [100.0]
        sent = []
        player = FakePlayer()
        player.position = 1400.0
        player.paused = False
        player.media_title = 'Ep 1'
        api = FakeSessionApi()
        api.item_id = 'item-ep1'
        api.media_source_id = 'ms-ep1'
        client = RemoteControlClient(
            {
                'server': 'emby',
                'remote_control_enabled': True,
                'ewt_realtime_sync': True,
            },
            player=player,
            session_api=api,
            enabled=True,
            clock=lambda: now[0],
        )
        client.episodes_by_title = {
            'Ep 1': {'item_id': 'item-ep1', 'media_source_id': 'ms-ep1'},
            'Ep 2': {'item_id': 'item-ep2', 'media_source_id': 'ms-ep2'},
        }
        client.realtime_sync._send_ws_message = lambda frame, **_: sent.append(frame) or True

        # Initial playback on Ep 1 and realtime active as primary
        client.publish_snapshot(
            {'position_sec': 1400.0, 'is_paused': False, 'media_title': 'Ep 1'},
            now=now[0],
        )
        client.realtime_sync.on_ws_connected(generation=1)
        _bind_realtime(client, True)
        now[0] += 0.2
        player.position = 1400.2
        client.publish_snapshot(
            {'position_sec': 1400.2, 'is_paused': False, 'media_title': 'Ep 1'},
            now=now[0],
        )
        sent.clear()

        # mpv auto-switches to Ep 2 at 0.2s BEFORE the next snapshot poll
        now[0] += 0.2
        player.media_title = 'Ep 2'
        player.position = 0.2
        client.realtime_sync.handle_message('WatchTogetherV2Target', {
            'Version': 2, 'InviteId': 'i', 'RoomId': 'r', 'Epoch': 'g', 'Rev': 1, 'MediaRev': 1,
            'ItemId': 'item-ep1', 'IsPrimary': True, 'Intent': 'play',
            'AnchorMs': 1400000, 'AnchorServerMs': 0, 'ServerSendMs': 400,
        })
        # No bogus Event(seek, item-ep1, 200ms) sent!
        self.assertEqual(sent, [])
        self.assertAlmostEqual(player.position, 0.2, delta=0.05)

        # Next regular poll detects Ep 2 and sends SwitchItem cleanly
        client.publish_snapshot(
            {'position_sec': 0.2, 'is_paused': False, 'media_title': 'Ep 2'},
            now=now[0],
        )
        msg_types = [f['MessageType'] for f in sent]
        self.assertEqual(msg_types, ['WatchTogetherV2Intent'])
        self.assertEqual(json.loads(sent[-1]['Data'])['action'], 'select')

    def test_remote_state_on_switched_ep_empty_title_and_stale_sample_seq(self):
        now = [100.0]
        sent = []
        player = FakePlayer()
        player.position = 20.0
        player.paused = False
        player.media_title = 'Ep 1'
        api = FakeSessionApi()
        api.item_id = 'item-ep1'
        api.media_source_id = 'ms-ep1'
        client = RemoteControlClient(
            {'server': 'emby', 'remote_control_enabled': True, 'ewt_realtime_sync': True},
            player=player, session_api=api, enabled=True, clock=lambda: now[0],
        )
        client.episodes_by_title = {
            'Ep 1': {'item_id': 'item-ep1', 'media_source_id': 'ms-ep1'},
            'Ep 2': {'item_id': 'item-ep2', 'media_source_id': 'ms-ep2'},
        }
        client.realtime_sync._send_ws_message = lambda frame, **_: sent.append(frame) or True

        client.publish_snapshot(client._snapshot(), now=now[0])
        client.realtime_sync.on_ws_connected(generation=1)
        _bind_realtime(client, True)
        now[0] += 0.2
        player.position = 20.2
        client.publish_snapshot(client._snapshot(), now=now[0])
        sent.clear()

        # Out-of-order _sample_seq: report thread sampled 70s earlier, WS sampled 102s later.
        player.position = 70.0
        older_snap = client._snapshot()
        now[0] += 0.2
        player.position = 102.0
        newer_snap = client._snapshot()
        self.assertTrue(client.realtime_sync.on_local_snapshot(newer_snap, now=now[0]))
        now[0] += 0.05
        # Delivering older_snap with a later wall clock must be rejected by _sample_seq.
        self.assertFalse(client.realtime_sync.on_local_snapshot(older_snap, now=now[0]))
        event_positions = [
            json.loads(f['Data'])['positionMs']
            for f in sent if f['MessageType'] == 'WatchTogetherV2Intent'
        ]
        self.assertEqual(event_positions, [102000])
        sent.clear()

        # Transition with temporarily empty media_title must not emit Ep 1 seek.
        now[0] += 0.2
        player.media_title = ''
        player.position = 0.2
        client.publish_snapshot(client._snapshot(), now=now[0])
        self.assertEqual(sent, [])

        # Once on Ep 2 before poll switches episode, remote State for Ep 1 must not seek Ep 2.
        player.media_title = 'Ep 2'
        player.position = 0.2
        self.assertFalse(client.realtime_sync.handle_message('WatchTogetherV2Target', {
            'Version': 2, 'InviteId': 'i', 'RoomId': 'r', 'Epoch': 'g', 'Rev': 2, 'MediaRev': 1,
            'ItemId': 'item-ep1', 'IsPrimary': True, 'Intent': 'play',
            'AnchorMs': 10000, 'AnchorServerMs': 0, 'AcceptedSeq': 3,
        }))
        self.assertAlmostEqual(player.position, 0.2, delta=0.05)
        self.assertEqual(sent, [])


if __name__ == '__main__':
    unittest.main()
