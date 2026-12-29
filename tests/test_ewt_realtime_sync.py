import json
import threading
import unittest
from unittest import mock

from utils.ewt_realtime_sync import (
    EwtRealtimeSyncClient,
    MSG_ACK,
    MSG_BUFFER,
    MSG_EVENT,
    MSG_FALLBACK,
    MSG_HELLO,
    MSG_LEAVE,
    MSG_PING,
    MSG_PONG,
    MSG_STATE,
    MSG_SWITCH_ITEM,
    MSG_WELCOME,
    compute_drift_correction,
)


class FakeMpv:
    def __init__(self, position=20.0, paused=False, speed=1.0, buffering=False, media_title='ep1.mkv'):
        self.position = float(position)
        self.paused = bool(paused)
        self.speed = float(speed)
        self.buffering = bool(buffering)
        self.media_title = str(media_title)
        self.commands = []

    def command(self, name, *args):
        self.commands.append((name, args))
        if name == 'get_property':
            prop = args[0]
            if prop == 'time-pos':
                return self.position
            if prop == 'pause':
                return self.paused
            if prop == 'duration':
                return 1800.0
            if prop == 'media-title':
                return self.media_title
            if prop == 'speed':
                return self.speed
            if prop == 'paused-for-cache':
                return self.buffering
        elif name == 'set_property':
            prop, val = args[0], args[1]
            if prop == 'pause':
                self.paused = bool(val)
            elif prop == 'speed':
                self.speed = float(val)
            return True
        elif name == 'seek':
            self.position = float(args[0])
            return True
        return True

    def snapshot(self):
        return {
            'position_sec': self.position,
            'is_paused': self.paused,
            'duration_sec': 1800.0,
            'media_title': self.media_title,
            'playback_rate': self.speed,
            'is_buffering': self.buffering,
        }


class EwtRealtimeSyncTests(unittest.TestCase):
    def setUp(self):
        self.now_mono = 100.0
        self.now_utc_ms = 1798436000000
        self.sent = []
        self.mpv = FakeMpv(position=20.0, paused=False, speed=1.0)
        self.client = EwtRealtimeSyncClient(
            device_id='etlp-rc-dev1',
            item_id='item-100',
            media_source_id='ms-1',
            play_session_id='ps-1',
            send_ws_message=lambda frame, **_: self.sent.append(frame) or True,
            get_snapshot=self.mpv.snapshot,
            player=self.mpv,
            clock=lambda: self.now_mono,
            utc_ms_clock=lambda: self.now_utc_ms,
        )

    def _sent_payload(self, index=-1):
        frame = self.sent[index]
        # Verify v1 wire rule: Client -> Server Data MUST be a JSON-encoded string.
        self.assertIsInstance(frame['Data'], str)
        return frame['MessageType'], json.loads(frame['Data'])

    def test_hello_welcome_and_ping_clock_calibration(self):
        self.assertTrue(self.client.on_ws_connected(generation=1))
        mtype, payload = self._sent_payload(0)
        self.assertEqual(mtype, MSG_HELLO)
        self.assertEqual(payload['protocolVersion'], 1)
        self.assertEqual(payload['itemId'], 'item-100')
        self.assertEqual(payload['positionMs'], 20000)

        self.client.handle_message(MSG_WELCOME, {
            'Accepted': True,
            'Mode': 'realtime',
            'RoomId': 'room-1',
            'PeerConnected': True,
            'HeartbeatIntervalMs': 5000,
            'State': {'Revision': 1},
        })
        self.assertTrue(self.client.is_realtime_active)
        self.assertEqual(self.client.revision, 1)

        # Advance 5s -> sends Ping
        self.now_mono += 5.0
        self.now_utc_ms += 5000
        t0 = self.now_utc_ms
        self.assertTrue(self.client.on_ws_tick(generation=1))
        mtype, ping = self._sent_payload(-1)
        self.assertEqual(mtype, MSG_PING)
        self.assertEqual(ping['seq'], 1)

        # Simulate 100ms RTT with +20ms server offset
        self.now_utc_ms = t0 + 100
        self.client.handle_message(MSG_PONG, {
            'Seq': 1,
            'ClientSentUtcMs': t0,
            'ServerReceivedUtcMs': t0 + 65,
            'ServerSentUtcMs': t0 + 75,
            'Mode': 'realtime',
            'PeerConnected': True,
        })
        self.assertAlmostEqual(self.client.rtt_ms, 90.0, delta=1.0)
        self.assertAlmostEqual(self.client.clock_offset_ms, 20.0, delta=1.0)

    def test_remote_state_applies_with_echo_suppression_and_sends_ack(self):
        self.client.on_ws_connected(generation=1)
        self.client.handle_message(MSG_WELCOME, {'Accepted': True, 'Mode': 'realtime', 'PeerConnected': True})
        self.sent.clear()

        # Peer sends pause at 42.5s
        self.assertTrue(self.client.handle_message(MSG_STATE, {
            'Revision': 3,
            'EventId': 'ev-peer-3',
            'Action': 'pause',
            'ItemId': 'item-100',
            'PositionMs': 42500,
            'IsPaused': True,
            'PlaybackRate': 1.0,
            'ServerUtcMs': self.now_utc_ms,
        }))

        self.assertTrue(self.mpv.paused)
        self.assertAlmostEqual(self.mpv.position, 42.5, delta=0.05)

        mtype, ack = self._sent_payload(-1)
        self.assertEqual(mtype, MSG_ACK)
        self.assertEqual(ack['eventId'], 'ev-peer-3')
        self.assertEqual(ack['revision'], 3)
        self.assertTrue(ack['applied'])
        self.assertTrue(ack['actualPaused'])

        # Snapshot poll immediately after remote apply MUST NOT echo a WatchTogetherSyncEvent
        self.sent.clear()
        self.now_mono += 0.2
        self.assertFalse(self.client.on_local_snapshot(self.mpv.snapshot()))
        self.assertEqual(self.sent, [])

        # After suppression window expires, a real user unpause emits Play event
        self.now_mono += 1.5
        self.mpv.paused = False
        self.assertTrue(self.client.on_local_snapshot(self.mpv.snapshot()))
        mtype, ev = self._sent_payload(-1)
        self.assertEqual(mtype, MSG_EVENT)
        self.assertEqual(ev['action'], 'play')
        self.assertFalse(ev['isPaused'])

    def test_fallback_and_disconnect_restore_playback_speed_to_one(self):
        self.mpv.speed = 1.05
        self.client.on_ws_connected(generation=1)
        self.client.handle_message(MSG_WELCOME, {'Accepted': True, 'Mode': 'realtime', 'PeerConnected': True})
        self.client.on_local_snapshot(self.mpv.snapshot())

        self.client.handle_message(MSG_FALLBACK, {
            'RoomId': 'room-1',
            'Revision': 5,
            'Reason': 'peer_disconnected',
            'ResetPlaybackRate': True,
        })
        self.assertEqual(self.client.mode, 'fallback')
        self.assertEqual(self.mpv.speed, 1.0)

        # Clean stop emits Leave
        self.sent.clear()
        self.client.on_stop(reason='playback_stopped')
        mtype, leave = self._sent_payload(-1)
        self.assertEqual(mtype, MSG_LEAVE)
        self.assertEqual(leave['reason'], 'playback_stopped')

    def test_buffering_emits_buffer_events_and_resets_speed(self):
        self.client.on_ws_connected(generation=1)
        self.client.handle_message(MSG_WELCOME, {'Accepted': True, 'Mode': 'realtime', 'PeerConnected': True})
        self.client.on_local_snapshot(self.mpv.snapshot())
        self.sent.clear()

        self.now_mono += 0.2
        self.mpv.buffering = True
        self.assertTrue(self.client.on_local_snapshot(self.mpv.snapshot()))
        mtype, buf = self._sent_payload(-1)
        self.assertEqual(mtype, MSG_BUFFER)
        self.assertEqual(buf['state'], 'buffering')

        self.sent.clear()
        self.now_mono += 1.0
        self.mpv.buffering = False
        self.assertTrue(self.client.on_local_snapshot(self.mpv.snapshot()))
        mtype, buf = self._sent_payload(-1)
        self.assertEqual(mtype, MSG_BUFFER)
        self.assertEqual(buf['state'], 'ready')

    def test_drift_convergence_uses_speed_then_restores_one_and_seeks_on_large_gap(self):
        self.assertEqual(compute_drift_correction(100), ('none', 1.0))
        self.assertEqual(compute_drift_correction(500), ('speed', 0.95))
        self.assertEqual(compute_drift_correction(-500), ('speed', 1.05))
        self.assertEqual(compute_drift_correction(2500), ('seek', 1.0))

        self.client.on_ws_connected(generation=1)
        self.client.handle_message(MSG_WELCOME, {'Accepted': True, 'Mode': 'realtime', 'PeerConnected': True})
        self.mpv.position = 20.6  # +600ms ahead of server 20.0s
        self.client.handle_message(MSG_PONG, {
            'Seq': 1,
            'ClientSentUtcMs': self.now_utc_ms - 50,
            'ServerReceivedUtcMs': self.now_utc_ms - 25,
            'ServerSentUtcMs': self.now_utc_ms - 20,
            'Mode': 'realtime',
            'PeerConnected': True,
            'State': {
                'PositionMs': 20000,
                'IsPaused': False,
                'PlaybackRate': 1.0,
                'WaitingForBuffer': False,
                'ServerUtcMs': self.now_utc_ms,
            },
        })
        self.assertAlmostEqual(self.mpv.speed, 0.94, delta=0.01)

        # Back inside 200ms deadzone -> speed restores to 1.0
        self.mpv.position = 20.05
        self.client.handle_message(MSG_PONG, {
            'Seq': 2,
            'Mode': 'realtime',
            'PeerConnected': True,
            'State': {
                'PositionMs': 20000,
                'IsPaused': False,
                'PlaybackRate': 1.0,
                'WaitingForBuffer': False,
                'ServerUtcMs': self.now_utc_ms,
            },
        })
        self.assertEqual(self.mpv.speed, 1.0)

        # Large 3.5s gap -> hard seek to 20.0s
        self.mpv.position = 23.5
        self.client.handle_message(MSG_PONG, {
            'Seq': 3,
            'Mode': 'realtime',
            'PeerConnected': True,
            'State': {
                'PositionMs': 20000,
                'IsPaused': False,
                'PlaybackRate': 1.0,
                'WaitingForBuffer': False,
                'ServerUtcMs': self.now_utc_ms,
            },
        })
        self.assertAlmostEqual(self.mpv.position, 20.0, delta=0.05)

    def test_sixty_seconds_new_and_legacy_pongs_do_not_seek_or_change_speed(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                self.mpv.position = 20
                self.client.on_ws_connected(generation=1)
                self.client.handle_message(MSG_WELCOME, {'Accepted': True, 'Mode': 'realtime', 'RoomId': 'r'})
                self.mpv.commands.clear()
                start = self.now_utc_ms
                for i in range(1, 25):
                    self.now_utc_ms += 2500
                    self.now_mono += 2.5
                    self.mpv.position += 2.5
                    self.client.on_local_snapshot(self.mpv.snapshot())
                    self.client.on_ws_tick(generation=1)
                    _, ping = self._sent_payload()
                    self.assertTrue(self.client.handle_message(MSG_PONG, {
                        'Seq': ping['seq'], 'RoomId': 'r', 'Mode': 'realtime',
                        'ServerSentUtcMs': self.now_utc_ms, 'ServerReceivedUtcMs': self.now_utc_ms,
                        'ClientSentUtcMs': self.now_utc_ms,
                        'State': {'ItemId': 'item-100', 'RoomId': 'r', 'IsPaused': False,
                                  'PositionMs': 20000 if legacy else 20000 + 2500 * i,
                                  'ServerUtcMs': start if legacy else self.now_utc_ms},
                    }))
                self.assertEqual(self.mpv.position, 80)
                self.assertEqual(self.mpv.commands, [])

    def test_replaced_and_wrong_item_clients_cannot_apply_room_state(self):
        self.client.on_ws_connected(generation=1)
        self.client.handle_message(MSG_WELCOME, {'Accepted': True, 'Mode': 'realtime', 'RoomId': 'r'})
        for room, item in [('other', 'item-100'), ('r', 'wrong')]:
            self.assertFalse(self.client.handle_message(MSG_PONG, {
                'RoomId': room, 'Mode': 'realtime',
                'State': {'ItemId': item, 'PositionMs': 90000, 'ServerUtcMs': self.now_utc_ms},
            }))
        self.client.handle_message(MSG_FALLBACK, {'Reason': 'connection_replaced'})
        self.now_mono += 5
        self.assertFalse(self.client.on_ws_tick(generation=1))
        self.assertFalse(self.client.handle_message(MSG_STATE, {
            'Action': 'activate', 'ItemId': 'item-100', 'PositionMs': 90000, 'Revision': 1,
        }))
        self.assertEqual(self.mpv.position, 20)
        self.client.on_ws_connected(generation=2)
        self.assertFalse(self.client.handle_message(MSG_FALLBACK, {'Reason': 'connection_replaced'}, generation=1))

    def test_retry_hello_only_when_server_requests_it_and_solo_keeps_rate(self):
        self.mpv.speed = 1.5
        self.client.on_ws_connected(generation=1)
        self.client.handle_message(MSG_WELCOME, {'Accepted': True, 'Mode': 'waiting', 'Reason': 'no_room'})
        self.now_mono += 16
        self.assertTrue(self.client.on_ws_tick(generation=1))
        self.client.handle_message(MSG_PONG, {'Mode': 'fallback', 'RequiresHello': True}, generation=1)
        self.assertEqual([f['MessageType'] for f in self.sent], [MSG_HELLO, MSG_PING, MSG_HELLO])
        self.client.on_ws_disconnected(generation=1)
        self.assertEqual(self.mpv.speed, 1.5)

    def test_failed_pause_ack_then_retry(self):
        self.client.on_ws_connected(generation=1)
        self.client.handle_message(MSG_WELCOME, {'Accepted': True, 'Mode': 'realtime'})
        state = {'Revision': 3, 'EventId': 'e', 'Action': 'pause', 'ItemId': 'item-100',
                 'PositionMs': 20000, 'IsPaused': True, 'ServerUtcMs': self.now_utc_ms}
        with mock.patch('utils.ewt_realtime_sync.mpv_set_pause', return_value=False):
            self.assertFalse(self.client.handle_message(MSG_STATE, state))
            self.assertFalse(self._sent_payload()[1]['applied'])
        self.assertTrue(self.client.handle_message(MSG_STATE, state))
        self.assertTrue(self._sent_payload()[1]['applied'])

    def test_slow_seek_waits_for_mpv_without_reissuing_the_command(self):
        self.client.on_ws_connected(generation=1)
        self.client.handle_message(MSG_WELCOME, {'Accepted': True, 'Mode': 'realtime'})
        clock = mock.Mock()
        clock.monotonic.side_effect = lambda: self.now_mono

        def elapsed(seconds):
            self.now_mono += seconds
            if self.now_mono >= 101.5:
                self.mpv.position = 70

        clock.sleep.side_effect = elapsed
        with mock.patch('utils.ewt_realtime_sync.time', clock), \
                mock.patch('utils.ewt_realtime_sync.mpv_seek', return_value=True) as seek:
            self.assertTrue(self.client.handle_message(MSG_STATE, {
                'Revision': 2, 'EventId': 'slow', 'Action': 'seek', 'ItemId': 'item-100',
                'PositionMs': 70000, 'IsPaused': True, 'ServerUtcMs': self.now_utc_ms,
            }, generation=1))
        seek.assert_called_once_with(self.mpv, 70, exact=True)
        self.assertEqual(self._sent_payload()[0], MSG_ACK)
        self.assertTrue(self._sent_payload()[1]['applied'])
        self.assertEqual(self._sent_payload()[1]['actualPositionMs'], 70000)

    def test_delayed_snapshot_can_include_normal_playback_after_seek(self):
        self.client.on_ws_connected(generation=1)
        self.client.handle_message(MSG_WELCOME, {'Accepted': True, 'Mode': 'realtime'})
        clock = mock.Mock()
        clock.monotonic.side_effect = [100.0, 101.6]

        def seek_with_late_snapshot(player, position, *, exact):
            player.position = position + 1.6
            return True

        with mock.patch('utils.ewt_realtime_sync.time', clock), \
                mock.patch('utils.ewt_realtime_sync.mpv_seek', side_effect=seek_with_late_snapshot):
            self.assertTrue(self.client.handle_message(MSG_STATE, {
                'Revision': 2, 'EventId': 'moving', 'Action': 'seek', 'ItemId': 'item-100',
                'PositionMs': 70000, 'IsPaused': False, 'ServerUtcMs': self.now_utc_ms,
            }, generation=1))
        self.assertEqual(self._sent_payload()[1]['actualPositionMs'], 71600)

    def test_confirmation_deadline_depends_on_whether_a_seek_was_issued(self):
        self.client.on_ws_connected(generation=1)
        self.client.handle_message(MSG_WELCOME, {'Accepted': True, 'Mode': 'realtime'})
        for action, target, timeout in [('pause', 20000, 0.75), ('seek', 70000, 1.8)]:
            with self.subTest(action=action):
                clock = mock.Mock()
                started = self.now_mono
                clock.monotonic.side_effect = lambda: self.now_mono
                clock.sleep.side_effect = lambda seconds: setattr(self, 'now_mono', self.now_mono + seconds)
                with mock.patch('utils.ewt_realtime_sync.time', clock), \
                        mock.patch('utils.ewt_realtime_sync.mpv_seek', return_value=True), \
                        mock.patch('utils.ewt_realtime_sync.mpv_set_pause', return_value=True):
                    self.assertFalse(self.client.handle_message(MSG_STATE, {
                        'Revision': 3, 'EventId': action, 'Action': action, 'ItemId': 'item-100',
                        'PositionMs': target, 'IsPaused': True, 'ServerUtcMs': self.now_utc_ms,
                    }, generation=1))
                self.assertAlmostEqual(self.now_mono - started, timeout, places=3)
                self.assertEqual(self._sent_payload()[1]['error'], 'state_unconfirmed')

    def test_intermediate_snapshot_during_remote_seek_cannot_emit_user_event(self):
        self.client.on_ws_connected(generation=1)
        self.client.handle_message(MSG_WELCOME, {'Accepted': True, 'Mode': 'realtime'})

        def delayed_seek(player, position, *, exact):
            self.assertTrue(exact)
            self.assertFalse(self.client.on_local_snapshot(player.snapshot()))
            player.position = position
            return True

        self.sent.clear()
        with mock.patch('utils.ewt_realtime_sync.mpv_seek', side_effect=delayed_seek):
            self.assertTrue(self.client.handle_message(MSG_STATE, {
                'Revision': 2, 'Action': 'seek', 'EventId': 'seek', 'ItemId': 'item-100',
                'PositionMs': 70000, 'IsPaused': False, 'ServerUtcMs': self.now_utc_ms,
            }))
        self.assertEqual([f['MessageType'] for f in self.sent], [MSG_ACK])

    def test_remote_switch_item_invokes_handler_and_reannounces_hello(self):
        switched = []
        client = EwtRealtimeSyncClient(
            device_id='etlp-rc-dev1',
            item_id='ep-1',
            send_ws_message=lambda frame, **_: self.sent.append(frame) or True,
            get_snapshot=self.mpv.snapshot,
            player=self.mpv,
            switch_item_handler=lambda **kw: switched.append(kw) or True,
            clock=lambda: self.now_mono,
            utc_ms_clock=lambda: self.now_utc_ms,
        )
        client.on_ws_connected(generation=1)
        mtype, hello = self._sent_payload(-1)
        self.assertIn('switch_item', hello['capabilities'])
        client.handle_message(MSG_WELCOME, {'Accepted': True, 'Mode': 'realtime', 'IsPrimary': False})

        self.sent.clear()
        self.assertTrue(client.handle_message(MSG_SWITCH_ITEM, {
            'ItemId': 'ep-2',
            'MediaSourceId': 'ms-2',
            'StartPositionMs': 5000,
            'IsPaused': False,
        }))
        self.assertEqual(len(switched), 1)
        self.assertEqual(switched[0]['item_id'], 'ep-2')
        mtype, hello2 = self._sent_payload(-1)
        self.assertEqual(mtype, MSG_HELLO)
        self.assertEqual(hello2['itemId'], 'ep-2')

    def test_pong_does_not_drift_seek_back_unreported_local_seek(self):
        self.client.on_ws_connected(generation=1)
        self.client.handle_message(MSG_WELCOME, {
            'Accepted': True, 'Mode': 'realtime', 'RoomId': 'r', 'State': {'Revision': 4},
        })
        self.mpv.position = 373.3
        self.client.on_local_snapshot(self.mpv.snapshot())
        self.client.handle_message(MSG_ACK, {'Accepted': True, 'Revision': 5})
        self.sent.clear()
        self.mpv.commands.clear()

        # User drags mpv to 102s right before Pong(rev=5, 374.5s) arrives.
        self.now_mono += 1.0
        self.now_utc_ms += 1000
        self.mpv.position = 374.3
        self.client.on_local_snapshot(self.mpv.snapshot())
        self.now_mono += 0.2
        self.now_utc_ms += 200
        self.mpv.position = 102.0
        self.client.handle_message(MSG_PONG, {
            'Seq': 1, 'RoomId': 'r', 'Mode': 'realtime',
            'ServerSentUtcMs': self.now_utc_ms, 'ServerReceivedUtcMs': self.now_utc_ms,
            'ClientSentUtcMs': self.now_utc_ms,
            'State': {
                'ItemId': 'item-100', 'RoomId': 'r', 'Revision': 5,
                'PositionMs': 374500, 'IsPaused': False, 'PlaybackRate': 1.0,
                'ServerUtcMs': self.now_utc_ms,
            },
        })
        # Must keep the user's seek and emit MSG_EVENT(seek) instead of pulling back.
        self.assertAlmostEqual(self.mpv.position, 102.0, delta=0.05)
        self.assertNotIn('seek', [cmd[0] for cmd in self.mpv.commands])
        mtype, ev = self._sent_payload(-1)
        self.assertEqual(mtype, MSG_EVENT)
        self.assertEqual(ev['action'], 'seek')
        self.assertEqual(ev['positionMs'], 102000)

    def test_inflight_stale_pong_does_not_drift_seek_back_just_sent_local_seek(self):
        self.client.on_ws_connected(generation=1)
        self.client.handle_message(MSG_WELCOME, {
            'Accepted': True, 'Mode': 'realtime', 'RoomId': 'r', 'State': {'Revision': 4},
        })
        self.mpv.position = 373.3
        self.client.on_local_snapshot(self.mpv.snapshot())
        self.client.handle_message(MSG_ACK, {'Accepted': True, 'Revision': 5})
        self.sent.clear()
        self.mpv.commands.clear()

        # Local seek is reported first (baseRevision=5), then stale Pong(rev=5) arrives before Ack(rev=6).
        self.now_mono += 0.2
        self.now_utc_ms += 200
        self.mpv.position = 102.0
        self.assertTrue(self.client.on_local_snapshot(self.mpv.snapshot()))
        self.mpv.commands.clear()

        self.now_mono += 0.05
        self.now_utc_ms += 50
        self.client.handle_message(MSG_PONG, {
            'Seq': 2, 'RoomId': 'r', 'Mode': 'realtime',
            'ServerSentUtcMs': self.now_utc_ms, 'ServerReceivedUtcMs': self.now_utc_ms,
            'ClientSentUtcMs': self.now_utc_ms,
            'State': {
                'ItemId': 'item-100', 'RoomId': 'r', 'Revision': 5,
                'PositionMs': 373550, 'IsPaused': False, 'PlaybackRate': 1.0,
                'ServerUtcMs': self.now_utc_ms,
            },
        })
        self.assertAlmostEqual(self.mpv.position, 102.0, delta=0.05)
        self.assertNotIn('seek', [cmd[0] for cmd in self.mpv.commands])

    def test_local_action_clears_stale_echo_suppression_for_rapid_toggle(self):
        self.client.on_ws_connected(generation=1)
        self.client.handle_message(MSG_WELCOME, {'Accepted': True, 'Mode': 'realtime'})
        self.client.handle_message(MSG_STATE, {
            'Revision': 2, 'EventId': 'remote-play', 'Action': 'play', 'ItemId': 'item-100',
            'PositionMs': 20000, 'IsPaused': False, 'ServerUtcMs': self.now_utc_ms,
        })
        self.sent.clear()

        # User pauses 0.4s after remote play, then resumes 0.4s later (still within 1.2s window).
        self.now_mono += 0.4
        self.mpv.position = 20.4
        self.mpv.paused = True
        self.assertTrue(self.client.on_local_snapshot(self.mpv.snapshot()))
        self.assertEqual(self._sent_payload(-1)[1]['action'], 'pause')

        self.now_mono += 0.4
        self.mpv.paused = False
        self.assertTrue(self.client.on_local_snapshot(self.mpv.snapshot()))
        self.assertEqual(self._sent_payload(-1)[1]['action'], 'play')

    def test_gradual_drift_still_triggers_hard_seek_with_active_snapshots(self):
        self.client.on_ws_connected(generation=1)
        self.client.handle_message(MSG_WELCOME, {
            'Accepted': True, 'Mode': 'realtime', 'RoomId': 'r', 'State': {'Revision': 1},
        })
        # Simulate slow drift across regular 0.2s polls until 2.5s behind server.
        for _ in range(25):
            self.now_mono += 0.2
            self.now_utc_ms += 200
            self.mpv.position += 0.1  # plays at half speed (gradual lag, <1.5s per tick)
            self.client.on_local_snapshot(self.mpv.snapshot())

        self.client.handle_message(MSG_PONG, {
            'Seq': 3, 'RoomId': 'r', 'Mode': 'realtime',
            'ServerSentUtcMs': self.now_utc_ms, 'ServerReceivedUtcMs': self.now_utc_ms,
            'ClientSentUtcMs': self.now_utc_ms,
            'State': {
                'ItemId': 'item-100', 'RoomId': 'r', 'Revision': 1,
                'PositionMs': 25000, 'IsPaused': False, 'PlaybackRate': 1.0,
                'ServerUtcMs': self.now_utc_ms,
            },
        })
        self.assertAlmostEqual(self.mpv.position, 25.0, delta=0.05)

    def test_consecutive_local_seeks_require_matching_event_id_ack_to_clear_guard(self):
        self.client.on_ws_connected(generation=1)
        self.client.handle_message(MSG_WELCOME, {
            'Accepted': True, 'Mode': 'realtime', 'RoomId': 'r', 'State': {'Revision': 5},
        })
        self.mpv.position = 20.0
        self.client.on_local_snapshot(self.mpv.snapshot())
        self.sent.clear()
        self.mpv.commands.clear()

        # First seek: 20s -> 70s
        self.now_mono += 0.2
        self.now_utc_ms += 200
        self.mpv.position = 70.0
        self.assertTrue(self.client.on_local_snapshot(self.mpv.snapshot()))
        _, ev1 = self._sent_payload(-1)
        self.assertEqual(ev1['action'], 'seek')
        self.assertEqual(ev1['positionMs'], 70000)

        # Second seek before first Ack returns: 70s -> 102s
        self.now_mono += 0.2
        self.now_utc_ms += 200
        self.mpv.position = 102.0
        self.assertTrue(self.client.on_local_snapshot(self.mpv.snapshot()))
        _, ev2 = self._sent_payload(-1)
        self.assertEqual(ev2['action'], 'seek')
        self.assertEqual(ev2['positionMs'], 102000)
        self.mpv.commands.clear()

        # First Ack + Pong reflecting first seek arrive; guard MUST remain active for ev2.
        self.now_mono += 0.05
        self.now_utc_ms += 50
        self.client.handle_message(MSG_ACK, {
            'Accepted': True, 'Revision': 6, 'EventId': ev1['eventId'],
        })
        self.client.handle_message(MSG_PONG, {
            'Seq': 1, 'RoomId': 'r', 'Mode': 'realtime',
            'ServerSentUtcMs': self.now_utc_ms, 'ServerReceivedUtcMs': self.now_utc_ms,
            'ClientSentUtcMs': self.now_utc_ms,
            'State': {
                'ItemId': 'item-100', 'RoomId': 'r', 'Revision': 6,
                'EventId': ev1['eventId'], 'PositionMs': 70050,
                'IsPaused': False, 'PlaybackRate': 1.0, 'ServerUtcMs': self.now_utc_ms,
            },
        })
        self.assertAlmostEqual(self.mpv.position, 102.0, delta=0.05)
        self.assertNotIn('seek', [cmd[0] for cmd in self.mpv.commands])

        # Rejected Ack for older ev1 must also NOT clear ev2's guard.
        self.client.handle_message(MSG_ACK, {
            'Accepted': False, 'Revision': 6, 'EventId': ev1['eventId'],
        })
        self.client.handle_message(MSG_PONG, {
            'Seq': 2, 'RoomId': 'r', 'Mode': 'realtime',
            'ServerSentUtcMs': self.now_utc_ms, 'ServerReceivedUtcMs': self.now_utc_ms,
            'ClientSentUtcMs': self.now_utc_ms,
            'State': {
                'ItemId': 'item-100', 'RoomId': 'r', 'Revision': 6,
                'EventId': ev1['eventId'], 'PositionMs': 70080,
                'IsPaused': False, 'PlaybackRate': 1.0, 'ServerUtcMs': self.now_utc_ms,
            },
        })
        self.assertAlmostEqual(self.mpv.position, 102.0, delta=0.05)
        self.assertNotIn('seek', [cmd[0] for cmd in self.mpv.commands])

        # Matching Ack for ev2 clears guard cleanly.
        self.client.handle_message(MSG_ACK, {
            'Accepted': True, 'Revision': 7, 'EventId': ev2['eventId'],
        })
        self.assertEqual(self.client.revision, 7)

    def test_pong_after_episode_auto_switch_does_not_emit_seek_for_previous_episode(self):
        self.client.on_ws_connected(generation=1)
        self.client.handle_message(MSG_WELCOME, {
            'Accepted': True, 'Mode': 'realtime', 'RoomId': 'r', 'IsPrimary': True,
            'State': {'Revision': 5},
        })
        self.mpv.position = 1400.0
        self.mpv.media_title = 'ep1.mkv'
        self.client.on_local_snapshot(self.mpv.snapshot())
        self.client.handle_message(MSG_ACK, {
            'Accepted': True, 'Revision': 6, 'EventId': self._sent_payload(-1)[1]['eventId'],
        })
        self.sent.clear()
        self.mpv.commands.clear()

        # mpv auto-advances to episode 2 at 0.2s before the next snapshot poll.
        self.now_mono += 0.2
        self.now_utc_ms += 200
        self.mpv.media_title = 'ep2.mkv'
        self.mpv.position = 0.2

        # Pong for ep1 arrives before poll detects the episode switch.
        self.client.handle_message(MSG_PONG, {
            'Seq': 1, 'RoomId': 'r', 'Mode': 'realtime',
            'ServerSentUtcMs': self.now_utc_ms, 'ServerReceivedUtcMs': self.now_utc_ms,
            'ClientSentUtcMs': self.now_utc_ms,
            'State': {
                'ItemId': 'item-100', 'RoomId': 'r', 'Revision': 6,
                'PositionMs': 1400200, 'IsPaused': False, 'PlaybackRate': 1.0,
                'ServerUtcMs': self.now_utc_ms,
            },
        })
        # Must neither emit a bogus seek on ep1 nor drift-seek ep2 back to 1400s.
        self.assertEqual(self.sent, [])
        self.assertAlmostEqual(self.mpv.position, 0.2, delta=0.05)
        self.assertNotIn('seek', [cmd[0] for cmd in self.mpv.commands])

    def test_concurrent_pong_with_stale_snapshot_cannot_revert_newer_local_seek(self):
        self.client.on_ws_connected(generation=1)
        self.client.handle_message(MSG_WELCOME, {
            'Accepted': True, 'Mode': 'realtime', 'RoomId': 'r', 'State': {'Revision': 5},
        })
        self.mpv.position = 20.0
        self.client.on_local_snapshot(self.mpv.snapshot())
        self.sent.clear()
        self.mpv.commands.clear()

        entered_get_snapshot = threading.Event()
        release_pong_thread = threading.Event()

        def blocking_snapshot():
            snap = {
                'position_sec': 70.0,
                'is_paused': False,
                'duration_sec': 1800.0,
                'media_title': 'ep1.mkv',
                'playback_rate': 1.0,
                'is_buffering': False,
            }
            entered_get_snapshot.set()
            release_pong_thread.wait(2.0)
            return snap

        self.client._get_snapshot = blocking_snapshot

        pong_payload = {
            'Seq': 1, 'RoomId': 'r', 'Mode': 'realtime',
            'ServerSentUtcMs': self.now_utc_ms, 'ServerReceivedUtcMs': self.now_utc_ms,
            'ClientSentUtcMs': self.now_utc_ms,
            'State': {
                'ItemId': 'item-100', 'RoomId': 'r', 'Revision': 5,
                'PositionMs': 20200, 'IsPaused': False, 'PlaybackRate': 1.0,
                'ServerUtcMs': self.now_utc_ms,
            },
        }
        ws_thread = threading.Thread(
            target=self.client.handle_message,
            args=(MSG_PONG, pong_payload),
        )
        ws_thread.start()
        self.assertTrue(entered_get_snapshot.wait(2.0))

        # Report thread observes drag #1 (70s) and drag #2 (102s) while WS thread is paused with stale 70s snapshot.
        self.now_mono += 0.2
        self.mpv.position = 70.0
        self.assertTrue(self.client.on_local_snapshot(self.mpv.snapshot()))
        self.now_mono += 0.2
        self.mpv.position = 102.0
        self.assertTrue(self.client.on_local_snapshot(self.mpv.snapshot()))

        # Resume WS thread with stale 70s snapshot; must be discarded.
        release_pong_thread.set()
        ws_thread.join(timeout=2.0)
        self.assertFalse(ws_thread.is_alive())

        event_positions = [
            json.loads(f['Data'])['positionMs']
            for f in self.sent
            if f['MessageType'] == MSG_EVENT
        ]
        self.assertEqual(event_positions, [70000, 102000])
        self.assertAlmostEqual(self.mpv.position, 102.0, delta=0.05)
        self.assertAlmostEqual(self.client._last_snapshot_pos, 102.0, delta=0.05)

    def test_remote_state_and_empty_media_title_cannot_control_switched_episode(self):
        self.client.on_ws_connected(generation=1)
        self.client.handle_message(MSG_WELCOME, {
            'Accepted': True, 'Mode': 'realtime', 'RoomId': 'r', 'State': {'Revision': 5},
        })
        self.mpv.position = 1400.0
        self.mpv.media_title = 'ep1.mkv'
        self.client.on_local_snapshot(self.mpv.snapshot())
        self.client.handle_message(MSG_ACK, {
            'Accepted': True, 'Revision': 6, 'EventId': self._sent_payload(-1)[1]['eventId'],
        })
        self.sent.clear()
        self.mpv.commands.clear()

        # Case 1: Ep 2 is playing at 0.2s, remote State for Ep 1 (seek to 10s) arrives.
        self.now_mono += 0.2
        self.mpv.media_title = 'ep2.mkv'
        self.mpv.position = 0.2
        self.assertFalse(self.client.handle_message(MSG_STATE, {
            'Revision': 7, 'EventId': 'remote-ep1-seek', 'Action': 'seek',
            'ItemId': 'item-100', 'PositionMs': 10000, 'IsPaused': False,
            'PlaybackRate': 1.0, 'ServerUtcMs': self.now_utc_ms,
        }))
        self.assertAlmostEqual(self.mpv.position, 0.2, delta=0.05)
        self.assertEqual(self.sent, [])
        self.assertNotIn('seek', [cmd[0] for cmd in self.mpv.commands])

        # Case 2: media_title temporarily empty during episode transition -> Pong, snapshot, and State all ignored.
        self.now_mono += 0.2
        self.mpv.media_title = ''
        self.mpv.position = 0.2
        self.assertFalse(self.client.on_local_snapshot(self.mpv.snapshot()))
        self.client.handle_message(MSG_PONG, {
            'Seq': 1, 'RoomId': 'r', 'Mode': 'realtime',
            'ServerSentUtcMs': self.now_utc_ms, 'ServerReceivedUtcMs': self.now_utc_ms,
            'ClientSentUtcMs': self.now_utc_ms,
            'State': {
                'ItemId': 'item-100', 'RoomId': 'r', 'Revision': 6,
                'PositionMs': 1400400, 'IsPaused': False, 'PlaybackRate': 1.0,
                'ServerUtcMs': self.now_utc_ms,
            },
        })
        self.assertFalse(self.client.handle_message(MSG_STATE, {
            'Revision': 7, 'EventId': 'remote-ep1-seek-2', 'Action': 'seek',
            'ItemId': 'item-100', 'PositionMs': 10000, 'IsPaused': False,
            'PlaybackRate': 1.0, 'ServerUtcMs': self.now_utc_ms,
        }))
        self.assertEqual(self.sent, [])
        self.assertAlmostEqual(self.mpv.position, 0.2, delta=0.05)

        # Case 3: Episode switches mid-apply before confirmation -> aborts without bogus Ack.
        self.mpv.media_title = 'ep1.mkv'
        self.mpv.position = 1400.0

        def seek_then_switch(player, position, *, exact):
            player.media_title = 'ep2.mkv'
            player.position = 0.2
            return True

        with mock.patch('utils.ewt_realtime_sync.mpv_seek', side_effect=seek_then_switch):
            self.assertFalse(self.client.handle_message(MSG_STATE, {
                'Revision': 8, 'EventId': 'remote-ep1-mid-switch', 'Action': 'seek',
                'ItemId': 'item-100', 'PositionMs': 10000, 'IsPaused': False,
                'PlaybackRate': 1.0, 'ServerUtcMs': self.now_utc_ms,
            }))
        self.assertEqual(self.sent, [])

    def test_concurrent_local_event_dispatch_cannot_send_older_seek_after_newer_seek(self):
        self.client.on_ws_connected(generation=1)
        self.client.handle_message(MSG_WELCOME, {
            'Accepted': True, 'Mode': 'realtime', 'RoomId': 'r', 'State': {'Revision': 5},
        })
        self.mpv.position = 20.0
        self.client.on_local_snapshot(self.mpv.snapshot())
        self.sent.clear()

        t1_committed = threading.Event()
        release_t1 = threading.Event()
        orig_dispatch = self.client._dispatch_local_snapshot_side_effects

        def delayed_dispatch(result):
            if result and result[3] and result[3]['positionMs'] == 70000:
                t1_committed.set()
                release_t1.wait(2.0)
            return orig_dispatch(result)

        self.client._dispatch_local_snapshot_side_effects = delayed_dispatch

        snap_70 = dict(self.mpv.snapshot(), position_sec=70.0)
        snap_102 = dict(self.mpv.snapshot(), position_sec=102.0)
        t1 = threading.Thread(target=self.client.on_local_snapshot, args=(snap_70, self.now_mono + 0.2))
        t1.start()
        self.assertTrue(t1_committed.wait(2.0))

        # Second drag (102s) commits and dispatches while first drag (70s) is paused before send.
        self.mpv.position = 102.0
        self.assertTrue(self.client.on_local_snapshot(snap_102, now=self.now_mono + 0.4))

        release_t1.set()
        t1.join(timeout=2.0)
        self.assertFalse(t1.is_alive())

        event_positions = [
            json.loads(f['Data'])['positionMs']
            for f in self.sent if f['MessageType'] == MSG_EVENT
        ]
        # Stale 70s event was superseded by 102s and dropped; never sent after 102s.
        self.assertEqual(event_positions, [102000])
        self.assertAlmostEqual(self.client._last_snapshot_pos, 102.0, delta=0.05)

    def test_drift_hard_seek_aborts_if_local_seek_happens_during_speed_reset(self):
        self.client.on_ws_connected(generation=1)
        self.client.handle_message(MSG_WELCOME, {
            'Accepted': True, 'Mode': 'realtime', 'RoomId': 'r', 'State': {'Revision': 1},
        })
        # Gradual drift + speed adjusted, then >2s drift triggers hard seek path
        self.mpv.position = 20.0
        self.client.on_local_snapshot(self.mpv.snapshot())
        self.client._speed_adjusted = True
        self.mpv.speed = 0.96
        for _ in range(25):
            self.now_mono += 0.2
            self.now_utc_ms += 200
            self.mpv.position += 0.1
            self.client.on_local_snapshot(self.mpv.snapshot())
        self.sent.clear()
        self.mpv.commands.clear()

        def drag_during_speed_reset(player, speed):
            player.speed = float(speed)
            # User drags to 102s right while drift hard-seek is resetting playback speed.
            self.now_mono += 0.1
            player.position = 102.0
            self.client.on_local_snapshot(player.snapshot())
            return True

        with mock.patch('utils.ewt_realtime_sync.mpv_set_speed', side_effect=drag_during_speed_reset):
            self.client.handle_message(MSG_PONG, {
                'Seq': 3, 'RoomId': 'r', 'Mode': 'realtime',
                'ServerSentUtcMs': self.now_utc_ms, 'ServerReceivedUtcMs': self.now_utc_ms,
                'ClientSentUtcMs': self.now_utc_ms,
                'State': {
                    'ItemId': 'item-100', 'RoomId': 'r', 'Revision': 1,
                    'PositionMs': 15000, 'IsPaused': False, 'PlaybackRate': 1.0,
                    'ServerUtcMs': self.now_utc_ms,
                },
            })

        # Old drift seek to 15s MUST NOT overwrite user's 102s drag!
        self.assertAlmostEqual(self.mpv.position, 102.0, delta=0.05)
        self.assertNotIn('seek', [cmd[0] for cmd in self.mpv.commands])
        self.assertAlmostEqual(self.client._last_snapshot_pos, 102.0, delta=0.05)

    def test_remote_state_does_not_pause_next_episode_if_switch_happens_during_seek(self):
        self.client.on_ws_connected(generation=1)
        self.client.handle_message(MSG_WELCOME, {
            'Accepted': True, 'Mode': 'realtime', 'RoomId': 'r', 'State': {'Revision': 5},
        })
        self.mpv.media_title = 'ep1.mkv'
        self.mpv.position = 1400.0
        self.mpv.paused = False
        self.client.on_local_snapshot(self.mpv.snapshot())
        self.sent.clear()
        self.mpv.commands.clear()

        def seek_triggers_episode_switch(player, position, *, exact):
            player.media_title = 'ep2.mkv'
            player.position = 0.2
            player.paused = False
            return True

        with mock.patch('utils.ewt_realtime_sync.mpv_seek', side_effect=seek_triggers_episode_switch), \
                mock.patch('utils.ewt_realtime_sync.mpv_set_pause') as pause_mock:
            self.assertFalse(self.client.handle_message(MSG_STATE, {
                'Revision': 6, 'EventId': 'ep1-seek-and-pause', 'Action': 'pause',
                'ItemId': 'item-100', 'PositionMs': 10000, 'IsPaused': True,
                'PlaybackRate': 1.0, 'ServerUtcMs': self.now_utc_ms,
            }))
            pause_mock.assert_not_called()

        self.assertFalse(self.mpv.paused)
        self.assertEqual(self.sent, [])

    def test_on_local_snapshot_in_waiting_and_fallback_modes_returns_false_without_exception(self):
        # Waiting mode before Welcome
        self.client.on_ws_connected(generation=1)
        self.assertEqual(self.client.mode, 'waiting')
        self.now_mono += 0.2
        self.mpv.position = 20.2
        self.assertFalse(self.client.on_local_snapshot(self.mpv.snapshot()))

        # Enter realtime then transition to fallback
        self.client.handle_message(MSG_WELCOME, {
            'Accepted': True, 'Mode': 'realtime', 'RoomId': 'r', 'State': {'Revision': 1},
        })
        self.client.handle_message(MSG_FALLBACK, {
            'RoomId': 'r', 'Revision': 2, 'Reason': 'peer_disconnected',
        })
        self.assertEqual(self.client.mode, 'fallback')
        self.now_mono += 0.2
        self.mpv.position = 25.0
        self.assertFalse(self.client.on_local_snapshot(self.mpv.snapshot()))

    def test_remote_pause_retries_transient_none_snapshot_and_never_echoes_play(self):
        # Case 1: transient None before seek recovers within budget -> seek + pause succeeds
        self.mpv.position = 10.0
        self.mpv.paused = False
        self.client.on_ws_connected(generation=1)
        self.client.handle_message(MSG_WELCOME, {
            'Accepted': True, 'Mode': 'realtime', 'RoomId': 'r', 'State': {'Revision': 1},
        })
        self.client.on_local_snapshot(self.mpv.snapshot())
        self.sent.clear()

        clock = mock.Mock()
        clock.monotonic.side_effect = lambda: self.now_mono
        clock.sleep.side_effect = lambda seconds: setattr(self, 'now_mono', self.now_mono + seconds)
        pre_none_left = [2]

        def pre_seek_flaky_snapshot():
            if pre_none_left[0] > 0:
                pre_none_left[0] -= 1
                return None
            return self.mpv.snapshot()

        self.client._get_snapshot = pre_seek_flaky_snapshot
        with mock.patch('utils.ewt_realtime_sync.time', clock):
            self.assertTrue(self.client.handle_message(MSG_STATE, {
                'Revision': 2, 'EventId': 'pause-pre-none', 'Action': 'pause',
                'ItemId': 'item-100', 'PositionMs': 30000, 'IsPaused': True,
                'PlaybackRate': 1.0, 'ServerUtcMs': self.now_utc_ms,
            }))
        self.assertTrue(self.mpv.paused)
        self.assertAlmostEqual(self.mpv.position, 30.0, delta=0.05)
        self.assertTrue(self._sent_payload(-1)[1]['applied'])

        # Case 2: transient None right after seek (before pause) recovers -> pause succeeds
        self.mpv.position = 10.0
        self.mpv.paused = False
        self.client._get_snapshot = self.mpv.snapshot
        self.now_mono += 2.0
        self.client.on_local_snapshot(self.mpv.snapshot())
        self.sent.clear()

        post_none_left = [0]

        def seek_causes_brief_none(player, position, *, exact):
            player.position = float(position)
            post_none_left[0] = 2
            return True

        def post_seek_flaky_snapshot():
            if post_none_left[0] > 0:
                post_none_left[0] -= 1
                return None
            return self.mpv.snapshot()

        self.client._get_snapshot = post_seek_flaky_snapshot
        with mock.patch('utils.ewt_realtime_sync.time', clock), \
                mock.patch('utils.ewt_realtime_sync.mpv_seek', side_effect=seek_causes_brief_none):
            self.assertTrue(self.client.handle_message(MSG_STATE, {
                'Revision': 3, 'EventId': 'pause-post-none', 'Action': 'pause',
                'ItemId': 'item-100', 'PositionMs': 30000, 'IsPaused': True,
                'PlaybackRate': 1.0, 'ServerUtcMs': self.now_utc_ms,
            }))
        self.assertTrue(self.mpv.paused)
        self.assertAlmostEqual(self.mpv.position, 30.0, delta=0.05)
        self.assertTrue(self._sent_payload(-1)[1]['applied'])

        # Case 3: persistent None after seek times out -> Ack(applied=False), and next poll MUST NOT emit play!
        self.mpv.position = 10.0
        self.mpv.paused = False
        self.client._get_snapshot = self.mpv.snapshot
        self.now_mono += 2.0
        self.client.on_local_snapshot(self.mpv.snapshot())
        self.sent.clear()

        permanently_none = [False]

        def seek_makes_snapshot_unavailable(player, position, *, exact):
            player.position = float(position)
            permanently_none[0] = True
            return True

        def unavailable_after_seek():
            if permanently_none[0]:
                return None
            return self.mpv.snapshot()

        self.client._get_snapshot = unavailable_after_seek
        with mock.patch('utils.ewt_realtime_sync.time', clock), \
                mock.patch('utils.ewt_realtime_sync.mpv_seek', side_effect=seek_makes_snapshot_unavailable):
            self.assertFalse(self.client.handle_message(MSG_STATE, {
                'Revision': 4, 'EventId': 'pause-timeout-none', 'Action': 'pause',
                'ItemId': 'item-100', 'PositionMs': 30000, 'IsPaused': True,
                'PlaybackRate': 1.0, 'ServerUtcMs': self.now_utc_ms,
            }))
        self.assertFalse(self.mpv.paused)
        mtype, ack = self._sent_payload(-1)
        self.assertEqual(mtype, MSG_ACK)
        self.assertFalse(ack['applied'])
        self.assertFalse(ack['actualPaused'])

        # Next regular poll after mpv recovers at 30.2s still playing must NOT emit ANY reverse event!
        self.sent.clear()
        permanently_none[0] = False
        self.now_mono += 0.2
        self.mpv.position = 30.2
        self.client.on_local_snapshot(self.mpv.snapshot())
        self.assertEqual(self.sent, [])

    def test_aborted_old_episode_state_does_not_overwrite_new_episode_position(self):
        self.mpv.media_title = 'ep1.mkv'
        self.mpv.position = 100.0
        self.mpv.paused = False
        self.client.on_ws_connected(generation=1)
        self.client.handle_message(MSG_WELCOME, {
            'Accepted': True, 'Mode': 'realtime', 'RoomId': 'r', 'IsPrimary': True,
            'State': {'Revision': 1},
        })
        self.client.on_local_snapshot(self.mpv.snapshot())
        self.sent.clear()

        def seek_interleaved_with_item_switch(player, position, *, exact):
            player.media_title = 'ep2.mkv'
            player.position = 0.2
            player.paused = False
            self.client.on_item_changed(
                'item-ep2', 'ms-ep2',
                snapshot={'position_sec': 0.2, 'is_paused': False, 'media_title': 'ep2.mkv'},
                generation=1,
            )
            return True

        with mock.patch('utils.ewt_realtime_sync.mpv_seek', side_effect=seek_interleaved_with_item_switch):
            self.assertFalse(self.client.handle_message(MSG_STATE, {
                'Revision': 2, 'EventId': 'ep1-old-cmd', 'Action': 'seek',
                'ItemId': 'item-100', 'PositionMs': 120000, 'IsPaused': False,
                'PlaybackRate': 1.0, 'ServerUtcMs': self.now_utc_ms,
            }, generation=1))

        # New episode position (0.2s) MUST NOT be overwritten with old episode's 100s!
        self.assertAlmostEqual(self.client._last_snapshot_pos, 0.2, delta=0.05)
        self.now_mono += 5.0
        self.assertTrue(self.client.on_ws_tick(generation=1))
        mtype, ping = self._sent_payload(-1)
        self.assertEqual(mtype, MSG_PING)
        self.assertEqual(ping['itemId'], 'item-ep2')
        self.assertEqual(ping['positionMs'], 200)

    def test_snapshot_unavailable_timeout_rebuilds_baseline_without_false_seek(self):
        self.mpv.position = 10.0
        self.mpv.paused = False
        self.client.on_ws_connected(generation=1)
        self.client.handle_message(MSG_WELCOME, {
            'Accepted': True, 'Mode': 'realtime', 'RoomId': 'r', 'State': {'Revision': 1},
        })
        self.client.on_local_snapshot(self.mpv.snapshot())
        self.sent.clear()

        clock = mock.Mock()
        clock.monotonic.side_effect = lambda: self.now_mono
        clock.sleep.side_effect = lambda seconds: setattr(self, 'now_mono', self.now_mono + seconds)
        self.client._get_snapshot = lambda: None

        with mock.patch('utils.ewt_realtime_sync.time', clock):
            self.assertFalse(self.client.handle_message(MSG_STATE, {
                'Revision': 2, 'EventId': 'unavail-timeout', 'Action': 'seek',
                'ItemId': 'item-100', 'PositionMs': 30000, 'IsPaused': True,
                'PlaybackRate': 1.0, 'ServerUtcMs': self.now_utc_ms,
            }))
        mtype, ack = self._sent_payload(-1)
        self.assertEqual(mtype, MSG_ACK)
        self.assertFalse(ack['applied'])

        # Player kept playing naturally to 12.0s during the 1.8s+0.2s outage; recovery MUST NOT emit seek(12000).
        self.sent.clear()
        self.client._get_snapshot = self.mpv.snapshot
        self.now_mono += 0.2
        self.mpv.position = 12.0
        self.mpv.paused = False
        self.assertFalse(self.client.on_local_snapshot(self.mpv.snapshot()))
        self.assertEqual(self.sent, [])
        self.assertAlmostEqual(self.client._last_snapshot_pos, 12.0, delta=0.05)


if __name__ == '__main__':
    unittest.main()
