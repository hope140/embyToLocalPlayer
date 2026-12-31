import unittest
from unittest import mock

import utils.net_tools as net_tools
import utils.player_manager as player_manager
from utils.player_manager import PlayerManager


class PlaylistPositionFallbackTests(unittest.TestCase):
    def make_manager(self, mpv):
        manager = PlayerManager.__new__(PlayerManager)
        manager.data = {}
        manager.player_kwargs = {'mpv': mpv}
        manager.playlist_time = {}
        manager.playlist_total_sec = {}
        manager.stop_realtime_playing_feedback = mock.Mock()
        return manager

    def test_mounted_preheat_starts_after_selected_source_even_with_shared_names(self):
        manager = self.make_manager(mock.Mock())
        manager.data = {'use_strm_local_path': True, 'basename': 'same.mkv'}
        entries = {name: {'media_path': name, 'use_strm_local_path': True,
                          'basename': 'same.mkv', 'is_start_file': name == 'current'}
                   for name in ('previous', 'current', 'next')}
        with mock.patch.object(player_manager, 'playlist_add_mpv', return_value=entries), \
                mock.patch.object(player_manager, 'preheat_local_media_paths') as warm:
            player_manager.BaseManager.playlist_add(manager)
        warm.assert_called_once_with(['next'])

    def test_position_fallback_fills_title_key_missing_records(self):
        mpv = mock.Mock()
        mpv.mpv_playlist_titles = ['EP1', 'EP2', 'EP3']
        mpv.mpv_stop_sec_by_pos = {2: 123}
        manager = self.make_manager(mpv)

        fake_stop_sec = mock.Mock(return_value=({'EP1': 45}, {'EP1': 3000}))
        with mock.patch.object(player_manager, 'stop_sec_mpv', fake_stop_sec), \
                mock.patch.object(player_manager.configs.raw, 'getboolean', return_value=False):
            manager.update_playlist_time_loop()

        self.assertEqual(manager.playlist_time, {'EP1': 45, 'EP3': 123})

    def test_position_fallback_does_not_overwrite_existing_title(self):
        mpv = mock.Mock()
        mpv.mpv_playlist_titles = ['EP1', 'EP2']
        mpv.mpv_stop_sec_by_pos = {1: 999, 0: 77}
        manager = self.make_manager(mpv)

        fake_stop_sec = mock.Mock(return_value=({'EP1': 45, 'EP2': 88}, {'EP1': 3000}))
        with mock.patch.object(player_manager, 'stop_sec_mpv', fake_stop_sec), \
                mock.patch.object(player_manager.configs.raw, 'getboolean', return_value=False):
            manager.update_playlist_time_loop()

        self.assertEqual(manager.playlist_time, {'EP1': 45, 'EP2': 88})

    def test_position_fallback_skips_bad_positions(self):
        mpv = mock.Mock()
        mpv.mpv_playlist_titles = ['EP1', 'EP2']
        mpv.mpv_stop_sec_by_pos = {-1: 123, 99: 456, 'bad': 789}
        manager = self.make_manager(mpv)

        fake_stop_sec = mock.Mock(return_value=({'EP1': 45}, {'EP1': 3000}))
        with mock.patch.object(player_manager, 'stop_sec_mpv', fake_stop_sec), \
                mock.patch.object(player_manager.configs.raw, 'getboolean', return_value=False):
            manager.update_playlist_time_loop()

        self.assertEqual(manager.playlist_time, {'EP1': 45})

    def sample_position(self, title, queue, *, change_epoch=False):
        mpv = mock.Mock()
        mpv.mpv_playlist_titles = ['EP1', 'EP2', 'EP3']
        mpv._etlp_positions_ready = True
        mpv._etlp_playlist_epoch = object()
        fields = []

        def read(command, name):
            fields.append(name)
            if name == 'playlist/1/title':
                if change_epoch:
                    mpv._etlp_playlist_epoch = object()
                if queue is None:
                    raise OSError('property unavailable')
                return queue[1]
            return {'media-title': title, 'time-pos': 97, 'speed': 1, 'playlist-current-pos': 1}.get(name)

        mpv.command.side_effect = read
        manager = self.make_manager(mpv)
        with mock.patch('utils.players.time.sleep', side_effect=OSError('stop sampling')), \
                mock.patch.object(player_manager.configs, 'ini_str_split', return_value=[]):
            manager.update_playlist_time_loop()
        self.assertNotIn('playlist', fields)
        return manager.playlist_time, mpv.mpv_stop_sec_by_pos, fields

    def test_moved_or_removed_entry_never_credits_the_previous_slot_owner(self):
        for queue in (['EP1', 'EP3', 'EP2'], ['EP1', 'EP3']):
            with self.subTest(queue=queue):
                times, positions, fields = self.sample_position('EP3', queue)
                self.assertEqual({'EP3': 97}, times)
                self.assertNotIn(1, positions)
                self.assertEqual(1, fields.count('playlist/1/title'))

    def test_missing_title_after_reorder_uses_only_a_known_live_entry(self):
        times, positions, _ = self.sample_position('', ['EP1', 'EP3', 'EP2'])
        self.assertEqual({'EP3': 97}, times)
        self.assertNotIn(1, positions)
        times, positions, _ = self.sample_position(None, ['EP1', 'unmanaged'])
        self.assertNotIn('EP2', times)
        self.assertFalse(positions)

    def test_matching_title_needs_no_probe_and_lagging_title_keeps_fallback(self):
        queue = ['EP1', 'EP2', 'EP3']
        times, _, fields = self.sample_position('EP2', queue)
        self.assertEqual({'EP2': 97}, times)
        self.assertNotIn('playlist/1/title', fields)
        for live in (queue, None, ['EP1', None, 'EP3']):
            times, positions, _ = self.sample_position('EP1', live)
            self.assertEqual({1: 97}, positions)
            self.assertEqual(97, times['EP2'])

    def test_queue_edit_during_entry_probe_discards_position(self):
        times, positions, _ = self.sample_position('EP3', ['EP1', 'EP2'], change_epoch=True)
        self.assertEqual({'EP3': 97}, times)
        self.assertEqual({}, positions)


class RealtimePlayingSenderTests(unittest.TestCase):
    def make_data(self):
        return {
            'server': 'emby',
            'scheme': 'https',
            'netloc': 'emby.example',
            'api_key': 'api-key',
            'device_id': 'device',
            'headers': {},
            'item_id': 'item',
            'media_source_id': 'source',
            'play_session_id': 'session',
        }

    def test_successful_request_returns_true(self):
        with mock.patch.object(net_tools, 'requests_urllib') as request:
            self.assertTrue(net_tools.realtime_playing_request_sender(
                self.make_data(), cur_sec=12, method='playing'))
        request.assert_called_once()

    def test_retried_failure_returns_false_without_claiming_success(self):
        with mock.patch.object(net_tools, 'requests_urllib', side_effect=RuntimeError('offline')) as request, \
                mock.patch.object(net_tools.time, 'sleep') as sleep:
            self.assertFalse(net_tools.realtime_playing_request_sender(
                self.make_data(), cur_sec=12, method='end'))
        self.assertEqual(request.call_count, 2)
        sleep.assert_called_once_with(1)


class UpdatePlaybackForEpsTests(unittest.TestCase):
    def make_manager(self, times=None):
        manager = PlayerManager.__new__(PlayerManager)
        manager.data = {}
        manager.player_kwargs = {'mpv': mock.Mock()}
        manager.playlist_total_sec = {}
        manager.playlist_time = times or {'EP1': 100, 'EP2': 200}
        manager.playlist_data = {
            'EP1': {'basename': 'ep1.strm', 'server': 'emby', 'total_sec': 3600 * 24,
                    'start_sec': 0, 'netloc': 'host', 'item_id': 'id1', 'order': 0,
                    'media_title': 'EP1', 'file_path': 'p1'},
            'EP2': {'basename': 'ep2.strm', 'server': 'emby', 'total_sec': 3600 * 24,
                    'start_sec': 0, 'netloc': 'host', 'item_id': 'id2', 'order': 1,
                    'media_title': 'EP2', 'file_path': 'p2'},
        }
        manager.emby_thin = mock.Mock()
        manager.emby_thin.get_playback_info.return_value = {
            'MediaSources': [{'RunTimeTicks': 27000000000, 'Id': 'id2'}],
        }
        return manager

    def test_episode_failure_does_not_drop_other_episodes(self):
        manager = self.make_manager()
        manager.emby_thin.get_playback_info.side_effect = [
            RuntimeError('emby down'),
            {'MediaSources': [{'RunTimeTicks': 27000000000, 'Id': 'id2'}]},
        ]
        updated = []

        with mock.patch.object(
                player_manager, 'update_server_playback_progress',
                side_effect=lambda stop_sec, data: updated.append((stop_sec, data['basename']))):
            manager.update_playback_for_eps()

        self.assertEqual(updated, [(200, 'ep2.strm')])

    def test_recheck_follows_selected_source_and_retains_item_identity(self):
        manager = self.make_manager(times={'EP1': 100})
        ep = manager.playlist_data['EP1']
        ep['media_source_id'] = 'source-b'
        manager.emby_thin.get_playback_info.return_value = {'MediaSources': [
            {'Id': 'source-a', 'ItemId': 'wrong', 'RunTimeTicks': 12 * 10 ** 7},
            {'Id': 'source-b', 'RunTimeTicks': 3600 * 10 ** 7},
        ]}
        with mock.patch.object(player_manager, 'update_server_playback_progress') as update, \
                mock.patch.object(manager, 'prefetch_next_ep_playback_info'):
            manager.update_playback_for_eps()
        update.assert_called_once_with(stop_sec=100, data=ep)
        self.assertEqual((ep['item_id'], ep['total_sec']), ('id1', 3600))

    def test_missing_selected_source_never_posts_against_default_version(self):
        manager = self.make_manager(times={'EP1': 100})
        ep = manager.playlist_data['EP1']
        ep['media_source_id'] = 'source-b'
        with mock.patch.object(player_manager, 'update_server_playback_progress') as update, \
                mock.patch.object(player_manager, 'check_miss_runtime_start_sec') as cache, \
                mock.patch.object(manager, 'prefetch_next_ep_playback_info'):
            manager.update_playback_for_eps()
        update.assert_not_called()
        cache.assert_called_once_with('host', 'id1', 'ep1.strm', stop_sec=100)
        self.assertEqual(ep['item_id'], 'id1')

    def test_known_runtime_episodes_update_directly(self):
        manager = self.make_manager()
        manager.playlist_data['EP1']['total_sec'] = 3000
        manager.playlist_data['EP2']['total_sec'] = 3000
        updated = []

        with mock.patch.object(
                player_manager, 'update_server_playback_progress',
                side_effect=lambda stop_sec, data: updated.append(stop_sec)):
            manager.update_playback_for_eps()

        self.assertEqual(updated, [100, 200])

    def test_failed_realtime_end_falls_back_for_unknown_short_episode(self):
        manager = self.make_manager(times={'EP1': 10})
        manager.playlist_data['EP1']['_playing_feedback_started'] = True
        fallback = []
        with mock.patch.object(player_manager, 'realtime_playing_request_sender', return_value=False), \
                mock.patch.object(
                    player_manager, 'update_server_playback_progress',
                    side_effect=lambda stop_sec, data: fallback.append(
                        (stop_sec, data.get('total_sec'), data.get('update_success')))), \
                mock.patch.object(manager, 'prefetch_next_ep_playback_info'):
            manager.update_playback_for_eps()

        self.assertEqual(fallback, [(10, 86400, None)])
        self.assertNotIn('update_success', manager.playlist_data['EP1'])

    def test_successful_realtime_end_is_the_only_stop(self):
        manager = self.make_manager(times={'EP1': 100})
        ep = manager.playlist_data['EP1']
        ep.update(_playing_feedback_started=True, total_sec=3000, scheme='http',
                  api_key='token', device_id='device', play_session_id='session',
                  media_source_id='source', headers={})
        with mock.patch.object(net_tools, 'requests_urllib') as request, \
                mock.patch.object(manager, 'prefetch_next_ep_playback_info'):
            manager.update_playback_for_eps()
        request.assert_called_once()
        self.assertTrue(request.call_args.args[0].endswith('/Sessions/Playing/Stopped'))
        self.assertEqual(request.call_args.kwargs['_json']['PositionTicks'], 100 * 10 ** 7)

    def test_already_closed_episode_skips_duplicate_final_report(self):
        manager = self.make_manager(times={'EP1': 100})
        manager.playlist_data['EP1'].update(total_sec=3000, _playing_feedback_ended=True)
        with mock.patch.object(player_manager, 'realtime_playing_request_sender') as end, \
                mock.patch.object(player_manager, 'update_server_playback_progress') as update, \
                mock.patch.object(manager, 'prefetch_next_ep_playback_info'):
            manager.update_playback_for_eps()
        end.assert_not_called()
        update.assert_not_called()


if __name__ == '__main__':
    unittest.main()
