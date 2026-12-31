import json
import threading
import unittest
from pathlib import Path
from unittest import mock

from utils.ewt_realtime_sync import (
    EwtRealtimeSyncClient, MSG_REGISTER, MSG_REPORT, MSG_INVITE, MSG_INTENT, MSG_TARGET,
    MSG_REVOKE, compute_drift_correction, is_ewt_realtime_message_type,
)

WIRE = json.loads((Path(__file__).parent / 'fixtures' / 'v2.json').read_text(encoding='utf-8'))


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
        self.now = 9.
        self.sent = []
        self.mpv = FakeMpv(position=120., paused=True)
        self.switch = mock.Mock(return_value=True)
        self.snapshot = mock.Mock(side_effect=self.mpv.snapshot)
        self.client = EwtRealtimeSyncClient(
            device_id='device-a', item_id='ep1', media_source_id='ms1', session_id='s1',
            send_ws_message=self.send, get_snapshot=self.snapshot,
            player=self.mpv, clock=lambda: self.now, switch_item_handler=self.switch,
        )
        self.client.on_ws_connected(generation=1)

    def send(self, frame, **_):
        self.assertIsInstance(frame['Data'], str)
        payload = json.loads(frame['Data'])
        self.assertEqual(2, payload['version'])
        self.sent.append((frame['MessageType'], payload))
        return True

    @property
    def body(self):
        return self.sent[-1][1]

    def invite(self, **kwargs):
        return self.client.handle_message(MSG_INVITE, dict(WIRE['invite'], **kwargs), generation=1)

    def target(self, **kwargs):
        return self.client.handle_message(MSG_TARGET, dict(WIRE['target'], **kwargs), generation=1)

    def bind(self, primary=False, paused=True, speed=1.):
        self.mpv.paused, self.mpv.speed = paused, speed
        self.assertTrue(self.invite(IsPrimary=primary))
        self.assertTrue(self.target(IsPrimary=primary, Intent='pause' if paused else 'play', BaseRate=speed))
        self.assertEqual(1, self.body['appliedRev'])
        self.sent.clear()

    def observe(self, dt=.2, **changes):
        self.now += dt
        for name, value in changes.items():
            setattr(self.mpv, name, value)
        return self.client.on_local_snapshot(self.mpv.snapshot())

    def seek_calls(self):
        return [c for c in self.mpv.commands if c[0] == 'seek']

    def test_shared_contract_encodes_and_echoes_real_observations(self):
        self.assertEqual(self.sent, [(MSG_REGISTER, dict(WIRE['register'], clientTag='etlp-mpv'))])
        self.assertTrue(self.invite())
        self.assertEqual(MSG_REPORT, self.sent[-1][0])
        for key, expected in WIRE['report'].items():
            if key != 'playbackId':
                self.assertEqual(expected, self.body[key], key)
        self.assertTrue(self.body['playbackId'])
        self.assertTrue(self.target())
        self.assertEqual((1, 1), (self.body['receivedRev'], self.body['appliedRev']))
        self.assertTrue(self.observe(position=180))
        self.assertEqual(MSG_INTENT, self.sent[-1][0])
        for key, expected in WIRE['intent'].items():
            self.assertEqual(expected, self.body[key], key)
        self.assertTrue(self.client.handle_message(MSG_REVOKE, WIRE['revoke'], generation=1))
        self.assertEqual('idle', self.client.mode)

    def test_no_plugin_no_room_or_disabled_has_zero_periodic_work(self):
        self.assertFalse(self.client.on_ws_connected(generation=1))
        self.assertFalse(is_ewt_realtime_message_type('WatchTogetherSyncWelcome'))
        for i in range(14400):
            if i == 7200:
                self.invite(Mode='dormant')
            self.observe(.25)
            self.client.on_ws_tick(generation=1)
            self.client.pump()
        self.assertEqual([MSG_REGISTER], [k for k, p in self.sent])
        self.snapshot.assert_not_called()
        self.assertEqual([], self.mpv.commands)
        self.client.enabled = False
        self.assertFalse(self.client.on_ws_connected(generation=2))

    def test_idle_then_ready_on_first_observation_without_extra_register(self):
        self.snapshot.side_effect = [None, self.mpv.snapshot()]
        self.invite()
        self.assertEqual('idle', self.body['phase'])
        self.assertIsNone(self.body['positionMs'])
        self.observe()
        self.client.pump()
        self.assertEqual('ready', self.body['phase'])
        self.assertEqual(1, sum(k == MSG_REGISTER for k, p in self.sent))

    def test_unanswered_invite_stops_reports_after_thirty_seconds_even_if_repeated(self):
        self.invite()
        for step in range(1, 1441):
            self.now += 2.5
            if step == 11:
                self.client.offer_message(MSG_INVITE, WIRE['invite'])
            self.client.on_ws_tick()
        self.assertEqual(12, sum(k == MSG_REPORT for k, _ in self.sent))
        self.assertEqual('idle', self.client.mode)
        self.assertFalse(self.target(AnchorMs=45000))
        self.assertEqual([], self.mpv.commands)

    def test_first_target_at_invite_deadline_is_rejected_before_next_tick(self):
        self.invite()
        self.now += 30
        self.assertFalse(self.target(AnchorMs=45000))
        self.assertFalse(self.client.on_ws_tick())
        self.assertEqual('idle', self.client.mode)
        self.assertEqual([], self.mpv.commands)

    def test_new_invite_restarts_window_then_uses_normal_target_lease(self):
        self.invite()
        self.now += 29
        self.assertTrue(self.invite(InviteId='i2'))
        self.now += 29.99
        self.assertFalse(self.target())
        self.assertTrue(self.target(InviteId='i2', EchoReportSeq=0))
        self.assertTrue(self.client.is_realtime_active)
        self.now += 10
        self.assertFalse(self.client.on_ws_tick())
        self.assertEqual('idle', self.client.mode)

    def test_wrong_room_invite_generation_or_epoch_never_executes(self):
        self.bind()
        for bad in [dict(RoomId='bad'), dict(Epoch='old'), dict(InviteId='old'),
                    dict(ItemId='other'), dict(Version=1), dict(BaseRate=float('nan'))]:
            self.assertFalse(self.target(Rev=2, AnchorMs=0, **bad))
        self.assertFalse(self.client.handle_message(MSG_TARGET, WIRE['target'], generation=0))
        self.assertFalse(self.client.handle_message(MSG_REVOKE, dict(WIRE['revoke'], Epoch='old')))
        self.assertEqual([], self.mpv.commands)
        self.assertTrue(self.client.is_realtime_active)

    def test_same_rev_is_idempotent_and_older_revision_ignored(self):
        self.bind()
        self.target(Rev=2, AnchorMs=10000)
        self.assertEqual(2, self.body['appliedRev'])
        self.target(Rev=2, AnchorMs=10000)
        self.assertFalse(self.target(Rev=1))
        self.assertEqual(1, len(self.seek_calls()))
        self.assertEqual([MSG_REPORT], [k for k, _ in self.sent])

    def test_reordered_samples_rejected(self):
        self.bind()
        older = dict(self.mpv.snapshot(), _sample_seq=10, position_sec=30)
        newer = dict(older, _sample_seq=11, position_sec=60)
        self.assertTrue(self.client.on_local_snapshot(newer))
        self.assertFalse(self.client.on_local_snapshot(older))
        self.assertEqual([60000], [p['positionMs'] for k, p in self.sent if k == MSG_INTENT])

    def test_rapid_local_seeks_require_exact_acceptance_before_correction(self):
        self.bind()
        self.observe(position=50)
        first = self.body['seq']
        self.observe(position=80)
        last = self.body['seq']
        self.target(Rev=2, AnchorMs=50000, AcceptedSeq=first)
        self.assertEqual([], self.seek_calls())
        self.target(Rev=3, AnchorMs=80000, AcceptedSeq=last)
        self.assertEqual(3, self.body['appliedRev'])
        self.assertEqual(80, self.mpv.position)
        self.assertEqual([], self.seek_calls())

    def test_third_seek_survives_interleaved_acknowledgements(self):
        self.bind()
        self.observe(position=45)
        first = self.body['seq']
        self.observe(position=225)
        second = self.body['seq']
        self.target(Rev=2, AnchorMs=45000, AcceptedSeq=first)
        self.observe(position=70)
        third = self.body['seq']
        self.target(Rev=3, AnchorMs=225000, AcceptedSeq=second)
        self.assertEqual(70, self.mpv.position)
        self.assertEqual([45000, 225000, 70000], [p['positionMs'] for k, p in self.sent if k == MSG_INTENT])
        self.assertFalse(self.target(Rev=2, AnchorMs=45000, AcceptedSeq=first))
        self.target(Rev=4, AnchorMs=70000, AcceptedSeq=third)
        self.assertEqual((4, 70000), (self.body['appliedRev'], self.body['positionMs']))
        self.assertEqual([], self.mpv.commands)

    def test_user_pause_can_follow_two_pending_seeks(self):
        self.bind(paused=False)
        self.observe(position=45)
        first = self.body['seq']
        self.observe(position=225)
        second = self.body['seq']
        self.target(Rev=2, Intent='play', AnchorMs=45000, AcceptedSeq=first)
        self.observe(paused=True)
        self.assertEqual(['seek', 'seek', 'pause'], [p['action'] for k, p in self.sent if k == MSG_INTENT])
        pause = self.body['seq']
        self.target(Rev=3, Intent='play', AnchorMs=225000, AcceptedSeq=second)
        self.target(Rev=4, Intent='pause', AnchorMs=225000, AcceptedSeq=pause)
        self.assertTrue(self.mpv.paused)
        self.assertEqual(4, self.body['appliedRev'])
        self.assertEqual([], self.mpv.commands)

    def test_pending_input_never_authorizes_an_unconfirmed_media_revision(self):
        self.bind()
        self.observe(position=45)
        first = self.body['seq']
        self.observe(position=225)
        self.target(Rev=2, MediaRev=2, AnchorMs=45000, AcceptedSeq=first, Hold='loading')
        self.observe(position=70)
        self.target(Rev=3, MediaRev=2, AnchorMs=45000, AcceptedSeq=first)
        self.observe(position=80)
        self.assertEqual([45000, 225000], [p['positionMs'] for k, p in self.sent if k == MSG_INTENT])
        self.assertEqual([], self.mpv.commands)

    def test_accepted_input_does_not_turn_native_seek_landing_into_an_intent(self):
        self.bind()
        self.observe(position=45)
        first = self.body['seq']
        with mock.patch('utils.ewt_realtime_sync.mpv_seek', return_value=True) as seek:
            self.target(Rev=2, AnchorMs=225000, AcceptedSeq=first)
            self.observe(position=225)
            self.client.pump()
            seek.assert_called_once()
        self.assertEqual([45000], [p['positionMs'] for k, p in self.sent if k == MSG_INTENT])
        self.assertEqual(2, self.body['appliedRev'])

    def test_failed_seek_send_releases_binding_and_never_replays_input(self):
        self.bind()
        with mock.patch.object(self.client, '_send_ws_message', return_value=False) as send:
            self.assertFalse(self.observe(position=180))
            send.assert_called_once()
        self.assertEqual('idle', self.client.mode)
        self.now += 2.5
        self.assertFalse(self.client.on_ws_tick())
        self.assertFalse(self.target(Rev=2, AnchorMs=45000))
        self.assertEqual(180, self.mpv.position)
        self.assertTrue(self.invite(InviteId='i2'))
        self.assertTrue(self.target(InviteId='i2', AnchorMs=180000))
        self.assertEqual([MSG_REPORT, MSG_REPORT], [k for k, _ in self.sent])
        self.assertEqual([], self.mpv.commands)

    def test_send_exception_keeps_user_pause_and_restores_owned_speed(self):
        self.bind(paused=False, speed=1.5)
        self.mpv.position = 120.4
        self.target(BaseRate=1.5, Intent='play')
        self.assertAlmostEqual(1.44, self.mpv.speed)
        with mock.patch.object(self.client, '_send_ws_message', side_effect=OSError):
            self.assertFalse(self.observe(paused=True))
        self.client.pump()
        self.assertEqual('idle', self.client.mode)
        self.assertTrue(self.mpv.paused)
        self.assertEqual(1.5, self.mpv.speed)

    def test_old_send_failure_cannot_release_replacement_invitation(self):
        self.bind()

        def replace_invite(frame, **kwargs):
            self.client.offer_message(MSG_INVITE, dict(WIRE['invite'], InviteId='replacement'))
            return False

        with mock.patch.object(self.client, '_send_ws_message', side_effect=replace_invite):
            self.assertFalse(self.observe(position=180))
        self.assertTrue(self.client.pump())
        self.assertEqual('replacement', self.body['inviteId'])
        self.assertTrue(self.target(InviteId='replacement', AnchorMs=180000))

    def test_failed_send_after_reconnect_cannot_release_new_binding(self):
        self.bind()

        def reconnect(frame, **kwargs):
            if frame['MessageType'] != MSG_INTENT:
                return self.send(frame, **kwargs)
            self.client.on_ws_disconnected(generation=1)
            self.client.on_ws_connected(generation=2)
            self.client.offer_message(MSG_INVITE, WIRE['invite'], generation=2)
            raise OSError()

        with mock.patch.object(self.client, '_send_ws_message', side_effect=reconnect):
            self.assertFalse(self.observe(position=180))
        self.assertTrue(self.client.pump())
        self.assertTrue(self.client.handle_message(MSG_TARGET, WIRE['target'], generation=2))
        self.assertTrue(self.client.is_realtime_active)

    def test_lost_report_does_not_abort_or_confirm_a_slow_successful_intent(self):
        self.bind()
        self.assertTrue(self.observe(position=180))
        pending = self.body['seq']
        self.now += 2.5
        with mock.patch.object(self.client, '_send_ws_message', return_value=False):
            self.assertFalse(self.client.on_ws_tick())
        for _ in range(4):
            self.now += 2.5
            self.assertTrue(self.client.on_ws_tick())
            self.target(Rev=2, AnchorMs=45000, EchoReportSeq=self.body['seq'])
        self.assertEqual(1, self.body['appliedRev'])
        self.assertEqual([], self.mpv.commands)
        self.target(Rev=3, AnchorMs=180000, AcceptedSeq=pending)
        self.assertEqual(3, self.body['appliedRev'])

    def test_failed_stop_does_not_unpause_playback_held_by_room(self):
        self.bind(paused=False)
        self.target(Rev=2, Intent='play', Hold='buffering')
        with mock.patch.object(self.client, '_send_ws_message', return_value=False):
            self.assertFalse(self.client.on_stop())
        self.client.pump()
        self.assertEqual('idle', self.client.mode)
        self.assertTrue(self.mpv.paused)

    def test_failed_select_send_preserves_new_personal_media(self):
        self.bind(primary=True)
        self.mpv.media_title = 'ep2.mkv'
        with mock.patch.object(self.client, '_send_ws_message', return_value=False):
            self.assertFalse(self.client.on_item_changed('ep2', 'ms2', self.mpv.snapshot()))
        self.assertEqual('idle', self.client.mode)
        self.assertEqual(('ep2', 'ms2'), (self.client.item_id, self.client.media_source_id))
        self.assertEqual([], self.mpv.commands)

    def test_pause_and_rapid_toggle_have_distinct_ordered_intents(self):
        self.bind()
        self.observe(paused=False)
        self.observe(paused=True)
        self.assertEqual(['play', 'pause'], [p['action'] for k, p in self.sent])
        self.assertLess(self.sent[0][1]['seq'], self.sent[1][1]['seq'])

    def test_persistent_buffer_survives_seek_and_recovery_does_not_echo(self):
        self.bind(paused=False)
        self.mpv.buffering = True
        self.target(Rev=2, AnchorMs=40000, Intent='play')
        self.assertEqual((2, 40000, True), (self.body['appliedRev'], self.body['positionMs'], self.body['buffering']))
        self.observe(8, buffering=False)
        self.assertFalse(self.body['buffering'])
        self.assertNotIn(MSG_INTENT, [k for k, _ in self.sent])

    def test_local_cache_wait_reports_recovery_without_seeking_or_pausing_itself(self):
        self.bind(paused=False)
        self.observe(buffering=True)
        self.assertTrue(self.body['buffering'])
        self.target(Rev=2, Intent='play', Hold='buffering', AnchorMs=118000)
        self.target(Rev=2, Intent='play', Hold='buffering', AnchorMs=118000)
        self.assertEqual([], self.mpv.commands)
        self.assertEqual(1, self.body['appliedRev'])
        self.observe(.5, buffering=False)
        self.assertFalse(self.body['buffering'])
        self.client.pump()
        self.assertEqual([], self.mpv.commands)
        self.target(Rev=3, Intent='play', AnchorMs=120000, AnchorServerMs=5700)
        self.assertEqual(3, self.body['appliedRev'])
        self.assertFalse(self.mpv.paused)
        self.assertEqual([], self.seek_calls())

    def test_user_pause_during_local_buffering_survives_recovery(self):
        self.bind(paused=False)
        self.observe(buffering=True)
        self.target(Rev=2, Intent='play', Hold='buffering')
        self.assertTrue(self.observe(1, paused=True))
        self.assertEqual('pause', self.body['action'])
        pause = self.body['seq']
        self.client.pump()
        self.observe(buffering=False)
        self.assertEqual((False, True), (self.body['buffering'], self.body['paused']))
        self.target(Rev=3, Intent='pause', AcceptedSeq=pause)
        self.assertEqual(3, self.body['appliedRev'])
        self.assertTrue(self.mpv.paused)
        self.assertEqual([], self.mpv.commands)
        self.assertEqual(['pause'], [p['action'] for k, p in self.sent if k == MSG_INTENT])

    def test_worker_observes_local_cache_pause_once_before_reporter(self):
        self.bind(paused=False)
        self.observe(buffering=True)
        goal = dict(Rev=2, Intent='play', Hold='buffering')
        self.target(**goal)
        self.mpv.paused = True
        self.target(**goal)
        self.assertEqual('pause', self.body.get('action'))
        self.observe()
        self.target(**goal)
        self.observe(buffering=False)
        self.assertFalse(self.body['buffering'])
        self.assertEqual(['pause'], [p['action'] for k, p in self.sent if k == MSG_INTENT])
        self.assertEqual([], self.mpv.commands)

    def test_pause_and_cache_recovery_in_one_sample_send_both_in_order(self):
        self.bind(paused=False)
        self.observe(buffering=True)
        self.target(Rev=2, Intent='play', Hold='buffering')
        self.sent.clear()
        self.observe(paused=True, buffering=False)
        self.assertEqual([MSG_INTENT, MSG_REPORT], [k for k, _ in self.sent])
        self.assertEqual('pause', self.sent[0][1]['action'])
        self.assertFalse(self.body['buffering'])
        self.assertTrue(self.body['paused'])

    def test_pending_room_pause_during_cache_fill_is_not_user_input(self):
        self.bind(paused=False)
        with mock.patch('utils.ewt_realtime_sync.mpv_set_pause', return_value=True) as pause:
            self.target(Rev=2, Intent='play', Hold='buffering')
            self.observe(buffering=True, paused=True)
            self.client.pump()
            pause.assert_called_once()
        self.assertNotIn(MSG_INTENT, [k for k, _ in self.sent])

    def test_unconfirmed_media_cannot_send_pause_when_cache_fills(self):
        self.invite()
        self.assertTrue(self.client.offer_message(MSG_TARGET, dict(WIRE['target'], Intent='play', Hold='buffering')))
        self.observe(paused=False, buffering=True)
        self.observe(paused=True)
        self.client.pump()
        self.assertNotIn(MSG_INTENT, [k for k, _ in self.sent])

    def test_recovered_player_waits_for_peer_only_after_its_recovery_echo(self):
        self.bind(paused=False)
        self.observe(buffering=True)
        wait = self.body['seq']
        goal = dict(Rev=2, Intent='play', Hold='buffering')
        self.target(**goal)
        self.observe(buffering=False)
        recovered = self.body['seq']
        self.target(EchoReportSeq=wait, **goal)
        self.assertEqual([], self.mpv.commands)
        self.target(EchoReportSeq=recovered, **goal)
        self.assertTrue(self.mpv.paused)
        self.assertEqual(2, self.body['appliedRev'])
        self.observe()
        self.assertNotIn(MSG_INTENT, [k for k, _ in self.sent])

    def test_user_pause_while_waiting_for_recovery_echo_is_kept(self):
        self.bind(paused=False)
        self.observe(buffering=True)
        wait = self.body['seq']
        goal = dict(Rev=2, Intent='play', Hold='buffering')
        self.target(**goal)
        self.observe(buffering=False)
        recovered = self.body['seq']
        self.target(EchoReportSeq=wait, **goal)
        self.observe(paused=True)
        self.assertEqual('pause', self.body.get('action'))
        pause = self.body['seq']
        self.target(EchoReportSeq=recovered, **goal)
        self.target(Rev=3, Intent='pause', AcceptedSeq=pause)
        self.assertTrue(self.mpv.paused)
        self.assertEqual([], self.mpv.commands)
        self.assertEqual(['pause'], [p['action'] for k, p in self.sent if k == MSG_INTENT])

    def test_hold_seek_that_starts_buffering_does_not_chain_a_pause(self):
        self.bind(paused=False)

        def seek(player, seconds, **_):
            player.position = seconds
            player.buffering = True
            return True

        with mock.patch('utils.ewt_realtime_sync.mpv_seek', side_effect=seek) as native_seek:
            self.target(Rev=2, Intent='play', Hold='buffering', AnchorMs=117000)
            native_seek.assert_called_once()
        self.assertTrue(self.body['buffering'])
        self.assertFalse(self.mpv.paused)
        self.assertEqual(1, self.body['appliedRev'])

    def test_explicit_pause_still_applies_while_local_cache_is_waiting(self):
        self.bind(paused=False)
        self.observe(buffering=True)
        self.target(Rev=2, Intent='pause', Hold='buffering', AnchorMs=120000)
        self.assertTrue(self.mpv.paused)
        self.assertEqual(2, self.body['appliedRev'])

    def test_pause_during_buffer_wait_is_not_automatically_undone(self):
        self.bind(paused=False)
        self.target(Rev=2, Intent='play', Hold='buffering')
        self.assertTrue(self.mpv.paused)
        self.target(Rev=3, Intent='pause')
        self.assertTrue(self.mpv.paused)
        self.assertEqual(3, self.body['appliedRev'])

    def next_clock_target(self, **changes):
        if self.client.is_realtime_active:
            self.client.handle_message(MSG_REVOKE, WIRE['revoke'])
        self.mpv.paused, self.mpv.buffering, self.mpv.speed, self.mpv.position = False, False, 2., 120.
        goal = dict(Intent='play', BaseRate=2, Origin={'Member': 'primary', 'Seq': 7})
        goal.update(changes)
        self.invite(IsPrimary=goal.get('IsPrimary', False))
        self.assertTrue(self.target(**goal))
        self.assertEqual(1, self.body['appliedRev'])
        self.sent.clear()
        self.mpv.commands.clear()
        return dict(goal, Rev=2, AnchorMs=120465)

    def test_continuous_clock_update_confirms_real_position_and_uses_local_speed(self):
        for delta in (350, 465, 1250, -465):
            with self.subTest(delta=delta):
                goal = self.next_clock_target()
                self.now += .5
                self.mpv.position = 121
                goal.update(AnchorMs=120000 + delta, Origin={'member': 'primary', 'sEq': 7})
                self.target(**goal)
                self.assertEqual([], self.seek_calls())
                self.assertEqual((121000, 2, 2, 2), (self.body['positionMs'], self.body['receivedRev'],
                                                    self.body['appliedRev'], self.body['baseRate']))
                self.assertAlmostEqual(2 * compute_drift_correction(-delta)[1], self.mpv.speed)
                self.observe(.25, position=121 + self.mpv.speed * .25)
                self.target(**goal)
                self.assertNotIn(MSG_INTENT, [k for k, _ in self.sent])
                self.assertEqual([], self.seek_calls())

    def test_clock_update_on_primary_with_peer_origin_does_not_seek_or_steer(self):
        goal = self.next_clock_target(IsPrimary=True, Origin={'Member': 'peer', 'Seq': 4})
        self.target(**goal)
        self.assertEqual((2, 120000), (self.body['appliedRev'], self.body['positionMs']))
        self.assertEqual([], self.mpv.commands)

    def test_clock_optimization_requires_valid_origin_on_both_targets(self):
        for origin in (None, {}, {'Member': 'admin', 'Seq': 7}, {'Member': 'primary'},
                       *({'Member': 'primary', 'Seq': seq} for seq in (True, 0, -1, '7', 7.5, 2**53))):
            with self.subTest(origin=origin):
                goal = self.next_clock_target(Origin=origin)
                self.target(**goal)
                self.assertEqual(1, len(self.seek_calls()))

    def test_clock_optimization_never_hides_explicit_or_discontinuous_targets(self):
        for change in (dict(Origin={'Member': 'peer', 'Seq': 7}), dict(Origin={'Member': 'primary', 'Seq': 8}),
                       dict(Origin=None), dict(Rev=3), dict(MediaRev=2), dict(MediaSourceId=''),
                       dict(IsPrimary=True), dict(IsPrimary=None), dict(BaseRate=1.5),
                       dict(Intent='pause'), dict(Hold='loading'), dict(AnchorMs=121251), dict(AnchorMs=118749)):
            with self.subTest(change=change):
                goal = self.next_clock_target()
                goal.update(change)
                self.target(**goal)
                self.assertEqual(1, len(self.seek_calls()))

    def test_clock_update_after_a_hold_or_unknown_native_state_uses_normal_alignment(self):
        goal = self.next_clock_target(Hold='loading')
        goal['Hold'] = ''
        self.target(**goal)
        self.assertEqual(1, len(self.seek_calls()))
        for state in (dict(is_buffering=True), dict(is_buffering=None), dict(is_paused=None)):
            with self.subTest(state=state):
                goal = self.next_clock_target()
                self.snapshot.side_effect = lambda: dict(self.mpv.snapshot(), **state)
                self.target(**goal)
                self.assertEqual(1, len(self.seek_calls()))
                self.snapshot.side_effect = self.mpv.snapshot

    def test_clock_update_cannot_replace_unobserved_user_actions(self):
        for reporter_first in (True, False):
            for action in ('seek', 'pause'):
                with self.subTest(reporter_first=reporter_first, action=action):
                    goal = self.next_clock_target()
                    if action == 'seek':
                        self.mpv.position = 42
                    else:
                        self.mpv.paused = True
                    self.client.offer_message(MSG_TARGET, dict(WIRE['target'], **goal))
                    if reporter_first:
                        self.client.on_local_snapshot(self.mpv.snapshot())
                    self.client.pump()
                    self.assertEqual([action], [p['action'] for k, p in self.sent if k == MSG_INTENT])
                    self.assertEqual([], self.mpv.commands)

    def test_first_ack_of_local_input_is_not_a_clock_adjustment(self):
        goal = self.next_clock_target()
        self.observe(0, position=45)
        goal.update(AnchorMs=45465, AcceptedSeq=self.body['seq'])
        self.target(**goal)
        self.assertEqual(1, len(self.seek_calls()))
        self.assertAlmostEqual(45.465, self.mpv.position)

    def test_clock_update_during_unconfirmed_seek_must_finish_normal_alignment(self):
        goal = self.next_clock_target()
        goal.update(Origin={'Member': 'primary', 'Seq': 8}, AnchorMs=60000)
        with mock.patch('utils.ewt_realtime_sync.mpv_seek', return_value=True):
            self.target(**goal)
            self.assertEqual(('seeking', 1), (self.body['phase'], self.body['appliedRev']))
        self.mpv.position = 60
        goal.update(Rev=3, AnchorMs=60465)
        self.target(**goal)
        self.assertEqual(1, len(self.seek_calls()))
        self.assertEqual((3, 60465), (self.body['appliedRev'], self.body['positionMs']))

    def test_clock_projection_on_slow_start_and_no_echo_repetition(self):
        self.mpv.paused = False
        self.invite()
        self.now += .1
        self.target(Intent='play', AnchorMs=120000, AnchorServerMs=5000,
                    ServerReceiveMs=20250, ServerSendMs=20250)
        self.assertAlmostEqual(135.3, self.mpv.position)
        self.assertEqual(1, self.body['appliedRev'])
        self.assertFalse(self.observe(position=135.5))
        self.assertEqual(1, len(self.seek_calls()))

    def start_slow_clock(self):
        # Server time is 4 seconds behind. The first 900 ms each way echo
        # is not sufficient on its own, so the initial offset is -4900 ms.
        self.invite()
        self.now = 10.8
        self.target(EchoReportSeq=self.body['seq'], ServerReceiveMs=5900, ServerSendMs=5900)
        return self.body['seq']

    def test_two_slow_echoes_calibrate_once_without_moving_a_frozen_target(self):
        seq = self.start_slow_clock()
        self.now = 12.6
        self.target(EchoReportSeq=seq, ServerReceiveMs=7700, ServerSendMs=7700)
        self.assertEqual([], self.mpv.commands)
        self.assertEqual(120, self.mpv.position)
        self.target(Rev=2, Intent='play', AnchorServerMs=7700, EchoReportSeq=0)
        self.assertEqual(120900, self.body['positionMs'])
        self.assertEqual(1, len(self.seek_calls()))
        self.assertNotIn(MSG_INTENT, [k for k, _ in self.sent])

    def test_slow_clock_averages_consistent_offsets_and_excludes_server_work(self):
        seq = self.start_slow_clock()
        self.now = 13.8
        # 3000 ms elapsed, 500 ms processing, second offset -3800 ms.
        self.target(Rev=2, Intent='play', EchoReportSeq=seq, ServerReceiveMs=8250, ServerSendMs=8750)
        self.assertEqual(124900, self.body['positionMs'])

    def test_exact_period_round_trip_survives_fractional_monotonic_seconds(self):
        self.now = .007
        self.invite()
        self.now = 1.807
        self.target(EchoReportSeq=self.body['seq'], ServerReceiveMs=5907, ServerSendMs=5907)
        self.now = 4.307
        self.target(Rev=2, Intent='play', AnchorServerMs=8057, EchoReportSeq=self.body['seq'],
                    ServerReceiveMs=8057, ServerSendMs=8057)
        self.assertEqual(121250, self.body['positionMs'])

    def test_slow_echo_independence_uses_send_times_instead_of_arrival_times(self):
        self.invite()
        first = self.body['seq']
        self.now = 9.5
        self.target(EchoReportSeq=0, ServerSendMs=4600)
        second = self.body['seq']
        self.now = 10.8
        self.target(EchoReportSeq=first, ServerReceiveMs=5900, ServerSendMs=5900)
        self.now = 11.95
        self.target(Rev=2, Intent='play', EchoReportSeq=second, ServerReceiveMs=6725, ServerSendMs=6725)
        self.assertEqual(122050, self.body['positionMs'])

    def test_slow_echo_window_includes_reports_sent_one_second_apart(self):
        self.invite()
        first = self.body['seq']
        self.now = 10
        self.target(EchoReportSeq=0, ServerSendMs=5100)
        second = self.body['seq']
        self.now = 10.8
        self.target(EchoReportSeq=first, ServerReceiveMs=5900, ServerSendMs=5900)
        self.now = 11.8
        self.target(Rev=2, Intent='play', EchoReportSeq=second, ServerReceiveMs=6900, ServerSendMs=6900)
        self.assertEqual(122800, self.body['positionMs'])

    def test_negative_client_interval_cannot_update_fallback(self):
        seq = self.start_slow_clock()
        self.now = 10.799
        self.target(EchoReportSeq=seq, ServerReceiveMs=6800, ServerSendMs=6800)
        self.now = 12.6
        self.target(Rev=2, Intent='play', EchoReportSeq=0)
        self.assertEqual(122700, self.body['positionMs'])

    def test_unmatched_repeated_and_reversed_echoes_cannot_confirm_a_slow_clock(self):
        seq = self.start_slow_clock()
        self.now = 12.6
        for echo in (seq + 1, seq - 1):
            self.target(EchoReportSeq=echo, ServerReceiveMs=7700, ServerSendMs=7700)
        self.target(EchoReportSeq=seq, ServerReceiveMs=7800, ServerSendMs=7600)
        self.target(Rev=2, Intent='play', AnchorServerMs=7700, EchoReportSeq=0)
        self.assertEqual(120000, self.body['positionMs'])
        self.assertEqual([], self.seek_calls())

    def test_inconsistent_slow_echoes_do_not_confirm_until_a_new_pair_agrees(self):
        seq = self.start_slow_clock()
        self.now = 12.6
        self.target(EchoReportSeq=seq, ServerReceiveMs=8000, ServerSendMs=8000)
        self.assertEqual([], self.mpv.commands)
        self.now = 13.3
        self.client.on_ws_tick()
        self.now = 15.1
        self.target(Rev=2, Intent='play', EchoReportSeq=self.body['seq'], ServerReceiveMs=10500, ServerSendMs=10500)
        self.assertEqual(126400, self.body['positionMs'])

    def test_new_invitation_does_not_reuse_previous_slow_echo(self):
        self.start_slow_clock()
        self.invite(InviteId='new')
        self.now = 12.6
        self.target(InviteId='new', Epoch='second', EchoReportSeq=self.body['seq'],
                    ServerReceiveMs=7700, ServerSendMs=7700, Intent='play', AnchorServerMs=7700)
        self.assertEqual(120000, self.body['positionMs'])
        self.assertEqual([], self.seek_calls())

    def test_long_echoes_cannot_override_a_measured_low_latency_clock(self):
        self.bind()
        for sent, server in ((11.5, 8900), (14, 11400)):
            self.now = sent
            self.assertTrue(self.client.on_ws_tick())
            self.now += 1.8
            self.target(EchoReportSeq=self.body['seq'], ServerReceiveMs=server, ServerSendMs=server)
        self.target(Rev=2, Intent='play', EchoReportSeq=0)
        self.assertEqual(126800, self.body['positionMs'])

    def test_slow_bootstrap_is_refined_only_by_normal_echoes(self):
        seq = self.start_slow_clock()
        self.now = 12.6
        self.target(EchoReportSeq=seq, ServerReceiveMs=7700, ServerSendMs=7700)
        for sent, server in ((13.3, 10700), (15.8, 13200)):
            self.now = sent
            self.assertTrue(self.client.on_ws_tick())
            self.now += 1.8
            self.target(EchoReportSeq=self.body['seq'], ServerReceiveMs=server, ServerSendMs=server)
        self.now = 18.3
        self.assertTrue(self.client.on_ws_tick())
        self.now = 18.5
        # A 200 ms sample at -3600 ms refines the -4000 ms estimate to -3900.
        self.target(Rev=2, Intent='play', EchoReportSeq=self.body['seq'], ServerReceiveMs=14800, ServerSendMs=14800)
        self.assertEqual(129600, self.body['positionMs'])

    def test_slow_pair_cannot_use_an_echo_from_an_earlier_lease_window(self):
        seq = self.start_slow_clock()
        # These echoes keep the lease alive but their RTT exceeds 2500 ms.
        self.now = 13.8
        self.target(EchoReportSeq=seq, ServerReceiveMs=8300, ServerSendMs=8300)
        self.assertTrue(self.client.on_ws_tick())
        self.now = 16.8
        self.target(EchoReportSeq=self.body['seq'], ServerReceiveMs=11300, ServerSendMs=11300)
        self.now = 19
        self.assertTrue(self.client.on_ws_tick())
        self.now = 20.8
        self.target(Rev=2, Intent='play', AnchorServerMs=15900, EchoReportSeq=self.body['seq'],
                    ServerReceiveMs=15900, ServerSendMs=15900)
        self.assertEqual(120000, self.body['positionMs'])

    def test_failed_report_is_not_an_echo_candidate_or_a_lease_renewal(self):
        self.start_slow_clock()
        self.now = 13.3
        with mock.patch.object(self.client, '_send_ws_message', return_value=False) as failed:
            self.assertFalse(self.client.on_ws_tick())
        seq = json.loads(failed.call_args.args[0]['Data'])['seq']
        self.now = 15.1
        self.target(EchoReportSeq=seq, ServerReceiveMs=10200, ServerSendMs=10200)
        self.assertTrue(self.client.is_realtime_active)
        self.now = 19
        self.assertFalse(self.client.on_ws_tick())
        self.assertEqual('idle', self.client.mode)

    def test_sixty_seconds_stable_play_no_writes_or_extra_reports(self):
        self.bind(paused=False)
        for i in range(1, 25):
            self.observe(2.5, position=120 + i * 2.5)
            self.client.on_ws_tick()
            self.target(Intent='play', EchoReportSeq=self.body['seq'], ServerReceiveMs=5000 + i * 2500,
                        ServerSendMs=5000 + i * 2500)
        self.assertEqual([MSG_REPORT] * 24, [k for k, _ in self.sent])
        self.assertEqual([], self.mpv.commands)

    def test_slow_seek_is_confirmed_from_fresh_sample_without_duplicate(self):
        self.bind()
        with mock.patch('utils.ewt_realtime_sync.mpv_seek', return_value=True) as seek:
            self.target(Rev=2, AnchorMs=180000)
            self.assertEqual('seeking', self.body['phase'])
            self.observe(3, position=180)
            self.client.pump()
            seek.assert_called_once()
        self.assertEqual((2, 180000), (self.body['appliedRev'], self.body['positionMs']))
        self.assertNotIn(MSG_INTENT, [k for k, _ in self.sent])

    def test_superseded_seek_cannot_confirm_newer_target(self):
        self.bind()
        with mock.patch('utils.ewt_realtime_sync.mpv_seek', return_value=True):
            self.target(Rev=2, AnchorMs=60000)
            self.target(Rev=3, AnchorMs=180000)
            self.observe(.2, position=0, buffering=True)
            self.client.pump()
            self.assertFalse(any(p.get('appliedRev') in (2, 3) for _, p in self.sent))
        self.observe(.2, position=60)
        self.client.pump()
        self.assertEqual(3, self.body['appliedRev'])
        self.assertEqual(180000, self.body['positionMs'])
        self.assertTrue(self.body['buffering'])

    def test_timeout_reports_failure_and_does_not_retry_forever(self):
        self.bind()
        with mock.patch('utils.ewt_realtime_sync.mpv_seek', return_value=True) as seek:
            self.target(Rev=2, AnchorMs=60000)
            for _ in range(6):
                self.now += 2.5
                self.client.on_ws_tick()
                self.target(Rev=2, AnchorMs=60000, EchoReportSeq=self.body['seq'])
            seek.assert_called_once()
        self.assertEqual('failed', self.body['phase'])
        self.assertEqual('seek_timeout', self.body['reason'])

    def test_failed_player_operation_is_not_success(self):
        self.bind()
        with mock.patch('utils.ewt_realtime_sync.mpv_set_pause', return_value=False):
            self.assertFalse(self.target(Rev=2, Intent='play'))
        self.assertEqual(('failed', 'pause_failed', 1),
                         (self.body['phase'], self.body['reason'], self.body['appliedRev']))

    def test_transient_missing_sample_waits_and_does_not_echo(self):
        self.bind()
        self.snapshot.side_effect = [None, self.mpv.snapshot(), dict(self.mpv.snapshot(), is_paused=False)]
        self.assertFalse(self.target(Rev=2, Intent='play'))
        self.observe()
        self.client.pump()
        self.assertEqual(2, self.body['appliedRev'])
        self.assertNotIn(MSG_INTENT, [k for k, _ in self.sent])

    def test_empty_or_wrong_title_never_moves_new_episode(self):
        self.bind()
        for title in ('', 'other'):
            self.mpv.media_title = title
            self.assertFalse(self.target(Rev=2, AnchorMs=0))
            self.assertFalse(self.observe(position=5))
        self.assertEqual([], self.seek_calls())
        self.assertEqual([], self.sent)

    def test_item_change_during_seek_does_not_pause_new_file(self):
        self.bind(paused=False)
        def swapped(*args, **kwargs):
            self.mpv.media_title = 'other'
            self.mpv.position = 2
            return True
        with mock.patch('utils.ewt_realtime_sync.mpv_seek', side_effect=swapped):
            self.assertFalse(self.target(Rev=2, AnchorMs=200000))
        self.assertFalse(self.mpv.paused)
        self.assertEqual([], self.sent)

    def test_primary_announces_rapid_selects_while_prior_target_still_pending(self):
        self.bind(primary=True)
        for n in (2, 3, 4):
            self.mpv.media_title = f'ep{n}'
            self.client.on_item_changed(f'ep{n}', f'ms{n}', self.mpv.snapshot())
        self.assertEqual(['ep2', 'ep3', 'ep4'], [p['itemId'] for k, p in self.sent])
        self.target(IsPrimary=True, Rev=4, MediaRev=4, ItemId='ep4', MediaSourceId='ms4',
                    AcceptedSeq=self.body['seq'])
        self.assertEqual(4, self.body['appliedRev'])
        self.switch.assert_not_called()

    def test_independent_peer_selection_stops_link_only(self):
        self.invite()
        previous = self.body['playbackId']
        self.target()
        self.client.on_item_changed('other', 'other', self.mpv.snapshot())
        self.assertEqual(('stop', 'different_item'), (self.body['action'], self.body['reason']))
        self.assertEqual(previous, self.body['playbackId'])
        self.assertFalse(self.client.is_realtime_active)
        self.assertEqual([], self.mpv.commands)

    def test_peer_selection_does_not_restore_the_old_speed_on_a_personal_file(self):
        self.bind()
        self.target(Rev=2, BaseRate=1.5)
        old_playback = self.body['playbackId']
        self.assertEqual(1.5, self.mpv.speed)
        self.mpv.commands.clear()
        self.mpv.media_title = 'own-video.mkv'
        self.assertTrue(self.client.on_item_changed('other', 'other-source', self.mpv.snapshot()))
        self.client.pump()
        self.assertFalse(self.client.on_stop())
        self.assertEqual([('stop', 'different_item', old_playback)],
                         [(p['action'], p['reason'], p['playbackId']) for k, p in self.sent if k == MSG_INTENT])
        self.assertEqual('idle', self.client.mode)
        self.assertEqual(1.5, self.mpv.speed)
        self.assertEqual([], self.mpv.commands)

    def test_peer_source_change_with_same_title_keeps_speed_even_if_socket_closes_during_stop(self):
        self.bind()
        self.target(Rev=2, BaseRate=1.5)
        self.mpv.commands.clear()

        def disconnect(frame, **kwargs):
            self.send(frame, **kwargs)
            self.client.on_ws_disconnected(generation=1)
            return False

        with mock.patch.object(self.client, '_send_ws_message', side_effect=disconnect):
            self.assertFalse(self.client.on_item_changed('ep1', 'another-source', self.mpv.snapshot()))
        self.client.pump()
        self.assertEqual(['different_item'], [p['reason'] for k, p in self.sent if k == MSG_INTENT])
        self.assertEqual('idle', self.client.mode)
        self.assertEqual(1.5, self.mpv.speed)
        self.assertEqual([], self.mpv.commands)

    def test_room_controlled_switch_keeps_ownership_of_its_inherited_speed(self):
        self.bind()
        self.target(Rev=2, BaseRate=1.5)

        def load(**kwargs):
            self.mpv.media_title = 'ep2.mkv'
            return 'ms2'

        self.switch.side_effect = load
        self.target(Rev=3, MediaRev=3, ItemId='ep2', MediaSourceId='ms2', BaseRate=1.5, Hold='loading')
        self.assertEqual(3, self.body['appliedRev'])
        self.client.handle_message(MSG_REVOKE, WIRE['revoke'])
        self.assertEqual(1., self.mpv.speed)
        self.assertNotIn(MSG_INTENT, [k for k, _ in self.sent])

    def test_revoke_keeps_a_personal_rate_change_on_the_same_playback(self):
        self.bind()
        self.target(Rev=2, BaseRate=1.5)
        self.mpv.speed = 1.25
        self.client.handle_message(MSG_REVOKE, WIRE['revoke'])
        self.assertEqual(1.25, self.mpv.speed)

    def test_explicit_first_peer_resync_loads_and_confirms_exact_media_once(self):
        self.invite()
        previous = self.body['playbackId']
        goal = dict(ItemId='ep2', MediaSourceId='ms2', AnchorMs=53000, Hold='resync', Intent='play')
        self.assertTrue(self.target(**goal))
        self.switch.assert_called_once()
        args = self.switch.call_args.kwargs
        self.assertEqual(('ep2', 'ms2', True), (args['item_id'], args['media_source_id'], args['is_paused']))
        self.assertEqual(('ep1', 0, 'loading'), (self.sent[-2][1]['itemId'], self.sent[-2][1]['mediaRev'],
                                               self.sent[-2][1]['phase']))
        self.assertNotEqual(previous, self.body['playbackId'])
        self.assertEqual(('ep2', 'ms2', 1, 1, 53000), (self.body['itemId'], self.body['mediaSourceId'],
                                                        self.body['mediaRev'], self.body['appliedRev'],
                                                        self.body['positionMs']))
        self.target(**goal)
        self.switch.assert_called_once()

    def test_first_mismatch_rejected_without_explicit_peer_resync(self):
        self.invite()
        for changes in ({}, {'Hold': 'loading'}, {'Hold': 'resync', 'IsPrimary': True},
                        {'Hold': 'resync', 'Rev': 2}, {'Hold': 'resync', 'MediaRev': 2, 'Rev': 2}):
            self.assertFalse(self.target(ItemId='ep2', MediaSourceId='ms2', **changes))
        self.assertFalse(self.target(MediaSourceId='other'))
        self.client.media_source_id = ''
        self.assertFalse(self.target(MediaSourceId='ms1'))
        self.invite(IsPrimary=True, InviteId='primary')
        self.assertFalse(self.target(InviteId='primary', Hold='resync', ItemId='ep2', IsPrimary=False))
        self.assertEqual('binding', self.client.mode)
        self.switch.assert_not_called()
        self.assertEqual([], self.mpv.commands)

    def test_switch_honours_exact_media_and_reports_real_properties(self):
        self.bind()
        self.target(Rev=2, MediaRev=2, ItemId='ep2', MediaSourceId='ms2', AnchorMs=30000, Hold='loading')
        kwargs = self.switch.call_args.kwargs
        self.assertEqual(('ep2', 'ms2', True), (kwargs['item_id'], kwargs['media_source_id'], kwargs['is_paused']))
        self.assertEqual('ep1', self.sent[0][1]['itemId'])
        self.assertEqual(('ep2', 2, 30000), (self.body['itemId'], self.body['appliedRev'], self.body['positionMs']))

    def test_latest_target_replaces_older_while_native_load_is_blocked(self):
        self.bind()
        waiting, finish = threading.Event(), threading.Event()
        def switch(**k):
            if k['item_id'] == 'ep2':
                waiting.set()
                finish.wait(3)
            self.mpv.media_title = k['item_id']
            return True
        self.switch.side_effect = switch
        def offer(n):
            return self.client.offer_message(MSG_TARGET, dict(WIRE['target'], Rev=n, MediaRev=n, ItemId=f'ep{n}'))
        self.assertTrue(offer(2))
        thread = threading.Thread(target=self.client.pump)
        thread.start()
        try:
            self.assertTrue(waiting.wait(1))
            self.assertTrue(offer(3))
            self.assertTrue(offer(4))
            self.now += 2.5
            self.assertTrue(self.client.on_ws_tick())
            self.assertEqual('loading', self.body['phase'])
        finally:
            finish.set()
            thread.join(3)
        self.client.pump()
        self.assertEqual(['ep2', 'ep4'], [call.kwargs['item_id'] for call in self.switch.call_args_list])
        self.assertEqual(('ep4', 4), (self.body['itemId'], self.body['appliedRev']))

    def test_switch_failure_keeps_old_identity(self):
        self.bind()
        self.switch.return_value = False
        self.assertFalse(self.target(Rev=2, MediaRev=2, ItemId='ep2'))
        self.assertEqual('ep1', self.client.item_id)
        self.assertEqual('failed', self.body['phase'])
        self.assertEqual(2, self.body['mediaRev'])

    def test_stale_sample_finishing_after_a_newer_local_seek_cannot_control(self):
        self.bind(paused=False)
        entered, finish = threading.Event(), threading.Event()
        def delayed():
            old = dict(self.mpv.snapshot(), _sample_seq=2, position_sec=122.5)
            entered.set()
            finish.wait(3)
            return old
        self.snapshot.side_effect = delayed
        t = threading.Thread(target=self.target, kwargs={'Intent': 'play'})
        t.start()
        try:
            self.assertTrue(entered.wait(1))
            self.client.on_local_snapshot(dict(self.mpv.snapshot(), _sample_seq=3, position_sec=42))
        finally:
            finish.set()
            t.join(3)
        self.assertEqual([42000], [p['positionMs'] for k, p in self.sent if k == MSG_INTENT])
        self.assertEqual([], self.mpv.commands)

    def test_native_read_interrupted_by_revoke_cannot_change_player(self):
        self.bind()
        def interrupted():
            self.client.offer_message(MSG_REVOKE, WIRE['revoke'])
            return self.mpv.snapshot()
        self.snapshot.side_effect = interrupted
        self.assertFalse(self.target(Rev=2, Intent='play', AnchorMs=5))
        self.assertEqual([], self.mpv.commands)
        self.assertEqual([], self.sent)

    def test_failed_slow_load_can_be_replaced_without_reviving_previous_epoch(self):
        self.bind()
        def disconnected(**kwargs):
            self.client.on_ws_disconnected(generation=1)
            self.client.on_ws_connected(generation=2)
            self.assertFalse(kwargs['valid']())
            return False
        self.switch.side_effect = disconnected
        self.assertFalse(self.target(Rev=2, MediaRev=2, ItemId='ep2'))
        self.assertEqual(MSG_REGISTER, self.sent[-1][0])
        self.assertFalse(self.client.offer_message(MSG_TARGET, WIRE['target'], generation=1))
        self.assertEqual('ep1', self.client.item_id)

    def test_drift_corrects_only_after_two_matching_large_samples(self):
        self.bind(paused=False)
        for _ in range(9):
            self.observe(.25, position=self.mpv.position + .5)
        self.target(Intent='play')
        self.assertFalse(self.seek_calls())
        self.observe(.25, position=self.mpv.position + .25)
        self.target(Intent='play')
        self.assertEqual(1, len(self.seek_calls()))
        self.assertAlmostEqual(122.5, self.mpv.position)
        self.observe(.2, position=122.7)
        self.client.pump()
        self.assertNotIn(MSG_INTENT, [k for k, _ in self.sent])

    def start_drift_seek(self):
        self.bind(paused=False)
        for _ in range(2):
            self.observe(2.5)  # playback stalls while the room advances to 125 s
            self.target(Intent='play')
        self.assertEqual('seeking', self.body['phase'])

    def test_drift_landing_keeps_pause_already_sampled_by_reporter(self):
        self.start_drift_seek()
        self.observe(paused=True)
        self.client.pump()
        self.observe()
        self.target(Intent='play')  # old target before the room accepts the pause
        self.assertEqual(['pause'], [p['action'] for k, p in self.sent if k == MSG_INTENT])
        self.assertTrue(self.mpv.paused)
        self.assertEqual([('seek', (125., 'absolute+exact'))], self.mpv.commands)

    def test_drift_landing_keeps_pause_seen_first_by_worker(self):
        self.start_drift_seek()
        self.mpv.paused = True
        self.target(Intent='play')
        self.observe()
        self.assertEqual(['pause'], [p['action'] for k, p in self.sent if k == MSG_INTENT])
        self.assertTrue(self.mpv.paused)
        self.client.handle_message(MSG_REVOKE, WIRE['revoke'])
        self.assertTrue(self.mpv.paused)

    def test_pause_while_drift_seek_is_still_in_flight_does_not_echo_landing(self):
        with mock.patch('utils.ewt_realtime_sync.mpv_seek', return_value=True) as seek:
            self.start_drift_seek()
            self.observe(paused=True)
            self.client.pump()
            self.assertEqual('pause', self.body.get('action'))
            self.target(Rev=2, Intent='pause', AnchorMs=125200, AcceptedSeq=self.body['seq'])
            self.observe(.2, position=125)
            self.client.pump()
            seek.assert_called_once()
        self.assertEqual(2, self.body['appliedRev'])
        self.assertTrue(self.mpv.paused)
        self.assertEqual(['pause'], [p['action'] for k, p in self.sent if k == MSG_INTENT])

    def test_resume_during_slow_drift_seek_survives_late_pause_acceptance(self):
        with mock.patch('utils.ewt_realtime_sync.mpv_seek', return_value=True) as seek:
            self.start_drift_seek()
            self.observe(paused=True)
            self.client.pump()
            pause = self.body['seq']
            self.observe(paused=False)
            self.assertEqual(['pause', 'play'], [p['action'] for k, p in self.sent if k == MSG_INTENT])
            play = self.body['seq']
            self.target(Rev=2, Intent='pause', AnchorMs=125200, AcceptedSeq=pause)
            self.observe(.1, position=125.5)
            self.client.pump()
            self.target(Rev=3, Intent='play', AcceptedSeq=play)
            seek.assert_called_once()
        self.assertFalse(self.mpv.paused)
        self.assertEqual(3, self.body['appliedRev'])
        self.assertFalse(self.mpv.commands)

    def test_revoke_during_drift_confirmation_discards_pending_pause(self):
        self.start_drift_seek()
        self.observe(paused=True)

        def revoke():
            self.client.offer_message(MSG_REVOKE, WIRE['revoke'])
            return self.mpv.snapshot()

        self.snapshot.side_effect = revoke
        self.client.pump()
        self.assertEqual('idle', self.client.mode)
        self.assertTrue(self.mpv.paused)
        self.assertNotIn(MSG_INTENT, [k for k, _ in self.sent])

    def test_new_pause_target_supersedes_pending_drift_observation(self):
        self.start_drift_seek()
        self.observe(paused=True)
        self.target(Rev=2, Intent='pause', AnchorMs=125000)
        self.assertEqual(2, self.body['appliedRev'])
        self.assertTrue(self.mpv.paused)
        self.assertNotIn(MSG_INTENT, [k for k, _ in self.sent])

    def test_media_change_during_drift_seek_cannot_infer_pause(self):
        self.start_drift_seek()
        self.mpv.paused = True
        self.mpv.media_title = 'ep2.mkv'
        self.target(Intent='play')
        self.assertTrue(self.mpv.paused)
        self.assertNotIn(MSG_INTENT, [k for k, _ in self.sent])

    def test_cache_wait_on_final_sample_cancels_drift_seek(self):
        self.bind(paused=False)
        self.observe(2.5)
        self.target(Intent='play')
        self.observe(2.5)
        self.snapshot.side_effect = [self.mpv.snapshot(), dict(self.mpv.snapshot(), is_buffering=True)]
        self.target(Intent='play')
        self.assertEqual([], self.mpv.commands)
        self.assertNotIn(MSG_INTENT, [k for k, _ in self.sent])

    def test_delayed_sample_with_stalled_or_slow_progress_is_not_a_seek(self):
        self.bind(paused=False)
        self.observe(2.5, position=120.)
        self.observe(2.5, position=120.25)
        self.observe(.25, position=120.5)
        self.assertNotIn(MSG_INTENT, [kind for kind, _ in self.sent])
        self.observe(2., position=119.)
        self.observe(2., position=122.5)
        self.assertEqual([('seek', 119000), ('seek', 122500)],
                         [(p['action'], p['positionMs']) for k, p in self.sent if k == MSG_INTENT])

    def test_unreported_seek_is_observed_before_clock_correction(self):
        self.bind(paused=False)
        self.mpv.position = 200.
        self.target(Intent='play')
        self.target(Intent='play')
        self.assertFalse(self.seek_calls())
        self.assertEqual(['seek'], [p['action'] for k, p in self.sent if k == MSG_INTENT])

    def test_pause_write_is_not_repeated_during_confirmation(self):
        self.bind(paused=False)
        with mock.patch('utils.ewt_realtime_sync.mpv_set_pause', return_value=True) as pause:
            self.target(Rev=2)
            self.observe(.2)
            self.client.pump()
            self.observe(.2, paused=True)
            self.client.pump()
            pause.assert_called_once()
        self.assertEqual(2, self.body['appliedRev'])

    def test_slow_playing_seek_must_be_confirmed_at_projected_time(self):
        self.bind(paused=False)
        with mock.patch('utils.ewt_realtime_sync.mpv_seek', return_value=True) as seek:
            self.target(Rev=2, Intent='play', AnchorMs=50000)
            self.observe(3, position=53)
            self.client.pump()
            seek.assert_called_once()
        self.assertEqual(2, self.body['appliedRev'])
        self.assertEqual(53000, self.body['positionMs'])

    def test_drift_speed_reset_rechecks_local_action_before_hard_seek(self):
        self.bind(paused=False)
        self.mpv.position = 120.4
        self.target(Intent='play')
        self.assertAlmostEqual(.96, self.mpv.speed)
        for _ in range(9):
            self.observe(.25, position=self.mpv.position + .5)
        self.target(Intent='play')
        self.mpv.speed = .96
        def user_seek(*args):
            self.mpv.position = 500
            return True
        with mock.patch('utils.ewt_realtime_sync.mpv_set_speed', side_effect=user_seek):
            self.target(Intent='play')
        self.assertEqual([], self.seek_calls())
        self.assertEqual(500000, self.body['positionMs'])

    def test_drift_thresholds_and_speed_is_not_user_rate(self):
        self.assertEqual(('none', 1), compute_drift_correction(-200))
        self.assertEqual(('speed', .94), compute_drift_correction(2000))
        self.assertEqual(('seek', 1), compute_drift_correction(-2001))
        self.bind(paused=False)
        self.mpv.position = 120.4
        self.target(Intent='play')
        self.assertAlmostEqual(.96, self.mpv.speed)
        self.observe(position=60)
        self.assertEqual('seek', self.body['action'])
        self.assertNotIn('baseRate', self.body)
        self.now += 2.5
        self.client.on_ws_tick()
        self.assertEqual(1, self.body['baseRate'])

    def test_primary_base_rate_can_be_changed_and_is_not_undone_on_exit(self):
        self.bind(primary=True, paused=False)
        self.observe(speed=1.5, position=120.2)
        self.assertEqual(('setRate', 1.5), (self.body['action'], self.body['baseRate']))
        self.target(Rev=2, BaseRate=1.5, IsPrimary=True, Intent='play', AcceptedSeq=self.body['seq'])
        self.client.handle_message(MSG_REVOKE, WIRE['revoke'])
        self.assertEqual(1.5, self.mpv.speed)

    def test_disconnect_restores_personal_speed_only_if_owned(self):
        self.bind(paused=False, speed=1.5)
        self.mpv.position = 120.4
        self.target(BaseRate=1.5, Intent='play')
        self.assertAlmostEqual(1.44, self.mpv.speed)
        self.client.on_ws_disconnected(generation=1)
        self.client.pump()
        self.assertEqual(1.5, self.mpv.speed)
        self.assertFalse(self.client.on_ws_tick())
        self.client.on_ws_connected(generation=2)
        self.assertFalse(self.client.on_ws_disconnected(generation=1))
        self.assertFalse(self.client.handle_message(MSG_TARGET, WIRE['target'], generation=1))

    def test_revoke_does_not_overwrite_personal_speed_or_pause_another_file(self):
        self.bind(paused=False)
        self.mpv.position = 120.4
        self.target(Intent='play')
        self.mpv.speed = 1.5
        self.mpv.media_title = 'ep2'
        self.client.handle_message(MSG_REVOKE, dict(WIRE['revoke'], Pause=True))
        self.assertEqual(1.5, self.mpv.speed)
        self.assertFalse(self.mpv.paused)

    def test_revoke_can_pause_bound_survivor(self):
        for delay in (0, 9.99):
            with self.subTest(delay=delay):
                self.bind(paused=False)
                self.mpv.commands.clear()
                self.now += delay
                self.client.handle_message(MSG_REVOKE, dict(WIRE['revoke'], Pause=True))
                self.client.pump()
                self.assertTrue(self.mpv.paused)
                self.assertEqual('idle', self.client.mode)
                self.assertEqual([('set_property', ('pause', True))], self.mpv.commands)

    def test_expired_revoke_before_tick_only_restores_owned_speed(self):
        self.bind(paused=False)
        self.mpv.position = 120.4
        self.target(Intent='play')
        self.assertAlmostEqual(.96, self.mpv.speed)
        self.now += 10.01
        self.client.handle_message(MSG_REVOKE, dict(WIRE['revoke'], Pause=True))
        self.assertEqual('idle', self.client.mode)
        self.assertEqual(1., self.mpv.speed)
        self.assertFalse(self.mpv.paused)

    def test_queued_survivor_pause_loses_authority_at_lease_deadline(self):
        self.bind(paused=False)
        self.assertTrue(self.client.offer_message(MSG_REVOKE, dict(WIRE['revoke'], Pause=True)))
        self.now += 10
        self.client.pump()
        self.assertEqual([], self.mpv.commands)
        self.assertEqual('idle', self.client.mode)

    def test_delayed_revoke_releases_only_a_temporary_room_pause(self):
        self.bind(paused=False)
        self.target(Rev=2, Intent='play', Hold='buffering')
        self.assertTrue(self.mpv.paused)
        self.client.offer_message(MSG_REVOKE, dict(WIRE['revoke'], Pause=True))
        self.now += 10
        self.client.pump()
        self.assertFalse(self.mpv.paused)
        self.assertEqual(1, self.mpv.commands.count(('set_property', ('pause', False))))

    def test_slow_rate_restoration_cannot_pause_after_the_deadline(self):
        self.bind(paused=False)
        self.mpv.position = 120.4
        self.target(Intent='play')

        def restore(player, rate):
            player.speed = rate
            self.now += 10
            return True

        with mock.patch('utils.ewt_realtime_sync.mpv_set_speed', side_effect=restore):
            self.client.handle_message(MSG_REVOKE, dict(WIRE['revoke'], Pause=True))
        self.assertEqual(1., self.mpv.speed)
        self.assertFalse(self.mpv.paused)

    def test_reconnect_discards_pending_survivor_pause(self):
        self.bind(paused=False)
        self.client.offer_message(MSG_REVOKE, dict(WIRE['revoke'], Pause=True))
        self.client.on_ws_disconnected(generation=1)
        self.client.on_ws_connected(generation=2)
        self.client.pump()
        self.assertFalse(self.mpv.paused)
        self.assertEqual([], self.mpv.commands)

    def test_replacement_invitation_does_not_inherit_pending_pause(self):
        self.bind(paused=False)
        self.client.offer_message(MSG_REVOKE, dict(WIRE['revoke'], Pause=True))
        self.invite(InviteId='replacement')
        self.assertEqual('binding', self.client.mode)
        self.assertFalse(self.body['paused'])
        self.assertEqual([], self.mpv.commands)

    def test_withdrawn_replacement_invitation_cannot_revive_an_old_pause(self):
        self.bind(paused=False)

        def changed_during_read():
            self.client.offer_message(MSG_INVITE, dict(WIRE['invite'], InviteId='replacement'))
            self.client.offer_message(MSG_INVITE, dict(WIRE['invite'], Mode='dormant'))
            return self.mpv.snapshot()

        self.snapshot.side_effect = changed_during_read
        self.client.handle_message(MSG_REVOKE, dict(WIRE['revoke'], Pause=True))
        self.assertEqual('idle', self.client.mode)
        self.assertEqual([], self.mpv.commands)

    def test_previous_room_stop_cannot_pause_newly_selected_media(self):
        self.bind(primary=True, paused=False)
        self.target(Rev=2, IsPrimary=True, BaseRate=1.5, Intent='play')
        self.mpv.commands.clear()
        self.mpv.media_title = 'other.mkv'
        self.client.on_item_changed('other', 'other-source', self.mpv.snapshot())
        self.client.handle_message(MSG_REVOKE, dict(WIRE['revoke'], Pause=True))
        self.assertFalse(self.mpv.paused)
        self.assertEqual(1.5, self.mpv.speed)
        self.assertEqual([], self.mpv.commands)

    def test_buffer_timeout_releases_only_the_owned_pause(self):
        self.bind(paused=False)
        self.target(Rev=2, Intent='play', Hold='buffering')
        self.assertTrue(self.mpv.paused)
        self.client.handle_message(MSG_REVOKE, dict(WIRE['revoke'], Reason='buffering_timeout'))
        self.assertFalse(self.mpv.paused)
        self.assertEqual(1, self.mpv.commands.count(('set_property', ('pause', False))))

    def test_expired_lease_releases_confirmed_load_pause_set_by_switch_handler(self):
        self.bind(paused=False)
        def load(**kwargs):
            self.mpv.media_title = 'ep2'
            self.mpv.paused = kwargs['is_paused']
            return 'ms2'
        self.switch.side_effect = load
        self.target(Rev=2, MediaRev=2, ItemId='ep2', MediaSourceId='ms2', Intent='play', Hold='loading')
        self.assertTrue(self.mpv.paused)
        self.assertEqual(2, self.body['appliedRev'])
        self.now += 10.1
        self.client.on_ws_tick()
        self.client.pump()
        self.assertFalse(self.mpv.paused)

    def test_pause_intent_and_preexisting_user_pause_survive_hold_expiry(self):
        self.bind()
        self.target(Rev=2, Intent='play', Hold='buffering')
        self.client.handle_message(MSG_REVOKE, WIRE['revoke'])
        self.assertTrue(self.mpv.paused)
        self.assertFalse(self.mpv.commands)
        self.bind(paused=False)
        self.target(Rev=2, Intent='play', Hold='buffering')
        self.target(Rev=3, Intent='pause', Hold='buffering')
        self.client.handle_message(MSG_REVOKE, WIRE['revoke'])
        self.assertTrue(self.mpv.paused)

    def test_hold_cleanup_does_not_resume_after_stop_or_on_new_media(self):
        for stop in ('local', 'survivor', 'other'):
            with self.subTest(stop=stop):
                self.bind(paused=False)
                self.target(Rev=2, Intent='play', Hold='loading')
                if stop == 'local':
                    self.client.on_stop()
                    self.client.pump()
                elif stop == 'survivor':
                    self.client.handle_message(MSG_REVOKE, dict(WIRE['revoke'], Pause=True))
                else:
                    self.mpv.media_title = 'other'
                    self.client.handle_message(MSG_REVOKE, WIRE['revoke'])
                self.assertTrue(self.mpv.paused)

    def test_failed_switch_must_never_resume_unconfirmed_file(self):
        self.bind(paused=False)
        def fail(**kwargs):
            self.mpv.paused = True
            return False
        self.switch.side_effect = fail
        self.target(Rev=2, MediaRev=2, ItemId='ep2', MediaSourceId='ms2', Intent='play', Hold='loading')
        self.client.handle_message(MSG_REVOKE, dict(WIRE['revoke'], Reason='failed'))
        self.assertTrue(self.mpv.paused)

    def test_stop_is_idempotent(self):
        self.bind()
        self.assertTrue(self.client.on_stop())
        self.assertFalse(self.client.on_stop())
        self.assertEqual([MSG_INTENT], [k for k, p in self.sent])
        self.assertEqual('playback_stopped', self.body['reason'])

    def test_stop_before_first_target_withdraws_observation_once(self):
        self.invite(IsPrimary=True)
        ready = self.body
        self.now += 1
        self.assertTrue(self.client.on_stop(generation=1))
        self.assertEqual([MSG_REGISTER, MSG_REPORT, MSG_REPORT], [k for k, _ in self.sent])
        self.assertEqual(dict(ready, seq=ready['seq'] + 1, clientSendMs=10000, phase='released',
                              positionMs=None, paused=False), self.body)
        self.assertEqual('idle', self.client.mode)
        self.assertFalse(self.client.on_stop())
        self.assertFalse(self.target(AnchorMs=45000))
        self.assertEqual([], self.mpv.commands)

    def test_stop_before_initial_sample_sends_only_release(self):
        self.assertTrue(self.client.offer_message(MSG_INVITE, WIRE['invite']))
        self.assertTrue(self.client.on_stop())
        self.client.pump()
        self.assertEqual([MSG_REGISTER, MSG_REPORT], [k for k, _ in self.sent])
        self.assertEqual((1, '', 'released', None),
                         (self.body['seq'], self.body['epoch'], self.body['phase'], self.body['positionMs']))
        self.snapshot.assert_not_called()

    def test_stop_cannot_withdraw_expired_or_wrong_generation_invite(self):
        self.assertFalse(self.client.on_stop())
        self.invite()
        self.assertFalse(self.client.on_stop(generation=0))
        self.assertEqual('binding', self.client.mode)
        self.now += 30
        self.assertFalse(self.client.on_stop())
        self.assertEqual('idle', self.client.mode)
        self.assertEqual([MSG_REGISTER, MSG_REPORT], [k for k, _ in self.sent])

    def test_failed_withdrawal_does_not_retry_or_restore_the_invite(self):
        self.invite()
        with mock.patch.object(self.client, '_send_ws_message', side_effect=OSError) as send:
            self.assertFalse(self.client.on_stop())
            self.assertFalse(self.client.on_stop())
            self.now += 2.5
            self.assertFalse(self.client.on_ws_tick())
            send.assert_called_once()
        self.assertEqual('idle', self.client.mode)
        self.assertFalse(self.target())

    def test_target_before_withdrawal_reservation_uses_active_stop(self):
        self.invite()
        transmit = self.client._out

        def activate(kind, data, b):
            if kind == MSG_REPORT:
                self.client.offer_message(MSG_TARGET, WIRE['target'])
            return transmit(kind, data, b)

        with mock.patch.object(self.client, '_out', side_effect=activate):
            self.assertTrue(self.client.on_stop())
        self.assertEqual([MSG_REGISTER, MSG_REPORT, MSG_INTENT], [k for k, _ in self.sent])
        self.assertEqual(('stop', 'epoch1', 2), (self.body['action'], self.body['epoch'], self.body['seq']))
        self.assertEqual('idle', self.client.mode)

    def test_withdrawal_discards_late_target_and_preserves_reconnected_binding(self):
        self.invite()
        late = []

        def reconnect(frame, **kwargs):
            if frame['MessageType'] != MSG_REPORT or json.loads(frame['Data'])['phase'] != 'released':
                return self.send(frame, **kwargs)
            late.append(self.target(AnchorMs=45000))
            self.client.on_ws_disconnected(generation=1)
            self.client.on_ws_connected(generation=2)
            self.client.offer_message(MSG_INVITE, dict(WIRE['invite'], InviteId='new'), generation=2)
            return False

        with mock.patch.object(self.client, '_send_ws_message', side_effect=reconnect):
            self.assertFalse(self.client.on_stop(generation=1))
        self.assertEqual([False], late)
        self.assertEqual([], self.mpv.commands)
        self.assertTrue(self.client.pump())
        self.assertEqual(('new', 'ready'), (self.body['inviteId'], self.body['phase']))

    def test_expired_lease_discards_late_target(self):
        self.bind(paused=False)
        self.now += 10.1
        self.assertFalse(self.target(Rev=2, AnchorMs=0))
        self.assertFalse(self.client.on_ws_tick())
        self.assertEqual('idle', self.client.mode)
        self.assertEqual([], self.mpv.commands)


if __name__ == '__main__':
    unittest.main()
