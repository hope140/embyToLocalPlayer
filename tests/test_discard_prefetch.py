import io
import unittest
from unittest import mock

import utils.prefetch as prefetch
import utils.player_manager as player_manager


class FakeResponse:
    def __init__(self, body=b'', status=200, headers=None, read_error=None):
        self._body = io.BytesIO(body)
        self.status = status
        self.code = status
        self.headers = headers or {}
        self.read_error = read_error
        self.read_sizes = []
        self.closed = False

    def getheader(self, name, default=None):
        return self.headers.get(name, default)

    def read(self, size=-1):
        self.read_sizes.append(size)
        if self.read_error:
            raise self.read_error
        return self._body.read(size)

    def close(self):
        self.closed = True


class DiscardPrefetchHttpTests(unittest.TestCase):
    url = 'https://media.example/video.mp4?token=secret'

    def test_known_size_requests_exact_inclusive_range_and_closes_response(self):
        response = FakeResponse(
            body=b'x' * 50,
            status=206,
            headers={'Content-Range': 'bytes 0-49/1000'},
        )
        with mock.patch.object(prefetch, 'requests_urllib', return_value=response) as request, \
                mock.patch('builtins.open', side_effect=AssertionError):
            self.assertTrue(prefetch.prefetch_http_range(self.url, 0, 0.05, size=1000))

        self.assertEqual(request.call_args.kwargs['headers'], {'Range': 'bytes=0-49'})
        self.assertEqual(response.read_sizes, [50])
        self.assertTrue(response.closed)

    def test_ignored_range_for_first_prefix_reads_only_requested_bytes(self):
        response = FakeResponse(body=b'x' * 1000, status=200, headers={'Content-Length': '1000'})
        with mock.patch.object(prefetch, 'requests_urllib', return_value=response):
            self.assertTrue(prefetch.prefetch_http_range(self.url, 0, 0.05, size=1000))
        self.assertEqual(response.read_sizes, [50])
        self.assertTrue(response.closed)

    def test_unknown_size_uses_head_then_range_and_closes_both_responses(self):
        head = FakeResponse(status=200, headers={'Content-Length': '1000'})
        ranged = FakeResponse(
            body=b'x' * 20,
            status=206,
            headers={'Content-Range': 'bytes 980-999/1000'},
        )
        with mock.patch.object(prefetch, 'requests_urllib', side_effect=[head, ranged]) as request:
            self.assertTrue(prefetch.prefetch_http_range(self.url, 0.98, 1))

        self.assertEqual(request.call_count, 2)
        self.assertEqual(request.call_args_list[0].kwargs['method'], 'HEAD')
        self.assertEqual(request.call_args_list[0].kwargs['retry'], 1)
        self.assertEqual(request.call_args_list[0].kwargs['timeout'], 10)
        self.assertEqual(request.call_args_list[1].kwargs['headers'], {'Range': 'bytes=980-999'})
        self.assertEqual(ranged.read_sizes, [20])
        self.assertTrue(head.closed)
        self.assertTrue(ranged.closed)

    def test_invalid_size_skips_network_without_creating_files(self):
        with mock.patch.object(prefetch, 'requests_urllib') as request:
            self.assertFalse(prefetch.prefetch_http_range(self.url, 0, 0.05, size=0))
            self.assertFalse(prefetch.prefetch_http_range(self.url, 0, 0.05, size='invalid'))
        request.assert_not_called()

    def test_head_without_length_closes_response_and_skips_range(self):
        head = FakeResponse(status=200)
        with mock.patch.object(prefetch, 'requests_urllib', return_value=head) as request:
            self.assertFalse(prefetch.prefetch_http_range(self.url, 0, 0.05))
        request.assert_called_once()
        self.assertTrue(head.closed)

    def test_mismatched_content_range_and_short_body_fail_safely(self):
        mismatched = FakeResponse(
            body=b'x' * 50,
            status=206,
            headers={'Content-Range': 'bytes 1-50/1000'},
        )
        with mock.patch.object(prefetch, 'requests_urllib', return_value=mismatched):
            self.assertFalse(prefetch.prefetch_http_range(self.url, 0, 0.05, size=1000))
        self.assertEqual(mismatched.read_sizes, [])
        self.assertTrue(mismatched.closed)

        short = FakeResponse(
            body=b'x' * 49,
            status=206,
            headers={'Content-Range': 'bytes 0-49/1000'},
        )
        with mock.patch.object(prefetch, 'requests_urllib', return_value=short):
            self.assertFalse(prefetch.prefetch_http_range(self.url, 0, 0.05, size=1000))
        self.assertEqual(short.read_sizes, [50, 1])
        self.assertTrue(short.closed)

    def test_response_read_error_is_best_effort_and_closes_response(self):
        response = FakeResponse(
            body=b'x' * 50,
            status=206,
            headers={'Content-Range': 'bytes 0-49/1000'},
            read_error=OSError('network failed'),
        )
        with mock.patch.object(prefetch, 'requests_urllib', return_value=response):
            self.assertFalse(prefetch.prefetch_http_range(self.url, 0, 0.05, size=1000))
        self.assertTrue(response.closed)

    def test_ignored_range_for_nonzero_start_is_skipped_without_reading(self):
        response = FakeResponse(body=b'x' * 1000, status=200, headers={'Content-Length': '1000'})
        with mock.patch.object(prefetch, 'requests_urllib', return_value=response):
            self.assertFalse(prefetch.prefetch_http_range(self.url, 0.98, 1, size=1000))
        self.assertEqual(response.read_sizes, [])
        self.assertTrue(response.closed)

    def test_repeated_progress_only_prefetches_two_ranges_once_per_episode(self):
        started = []
        helper = mock.Mock(return_value=True)

        class ImmediateThread:
            def __init__(self, target, args=(), kwargs=None, daemon=None):
                self.target = target
                self.args = args
                self.kwargs = kwargs or {}
                started.append((target, args, self.kwargs, daemon))

            def start(self):
                self.target(*self.args, **self.kwargs)

        manager = player_manager.PrefetchManager.__new__(player_manager.PrefetchManager)
        manager.playlist_data = {
            'current': {
                'media_path': 'https://media.example/current.mp4',
                'netloc': 'media.example',
                'file_path': '/media/current.mp4',
                'total_sec': 100,
            },
            'next': {
                'media_path': 'https://media.example/next.mp4',
                'stream_url': self.url,
                'netloc': 'media.example',
                'file_path': '/media/next.mp4',
                'total_sec': 100,
                'basename': 'next.mp4',
                'size': 1000,
            },
        }
        manager.player_kwargs = {}

        manager.playlist_time = {'current': 95}
        manager.playing_feedback_stop_event = mock.Mock()
        manager.playing_feedback_stop_event.is_set.side_effect = [False, False, True]
        with mock.patch.object(player_manager, 'prefetch_http_range', helper), \
                mock.patch.object(player_manager.threading, 'Thread', ImmediateThread), \
                mock.patch.object(player_manager.configs.raw, 'getfloat', return_value=90), \
                mock.patch.object(player_manager.configs.raw, 'get',
                                  side_effect=lambda section, key, fallback=None: {
                                      'prefetch_host': 'media.example', 'prefetch_path': '/media',
                                  }.get(key, fallback)), \
                mock.patch.object(player_manager.configs, 'check_str_match', return_value=True):
            manager.prefetch_next_ep_loop()

        self.assertEqual(len(started), 2)
        self.assertEqual(helper.call_args_list, [
            mock.call(self.url, 0, 0.08, size=1000),
            mock.call(self.url, 0.98, 1, size=1000),
        ])

    def test_prefetch_closed_playback_never_creates_an_http_request(self):
        manager = player_manager.PrefetchManager(
            data={'server': 'emby', 'scheme': 'https', 'netloc': 'example.test', 'api_key': 'test'})
        manager.playing_feedback_stop_event.set()
        manager.playlist_time = {'A': 99}
        manager.playlist_data = {'A': {}, 'B': {}}
        with mock.patch.object(player_manager.configs.raw, 'getfloat', return_value=0), \
                mock.patch.object(player_manager.configs.raw, 'get', return_value='example.test'), \
                mock.patch.object(player_manager, 'prefetch_http_range') as hint:
            manager.prefetch_next_ep_loop()
        hint.assert_not_called()


if __name__ == '__main__':
    unittest.main()
