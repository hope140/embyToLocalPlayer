import threading
import time
import urllib.parse

from utils.configs import configs, MyLogger
from utils.prefetch import prefetch_http_range
from utils.emby_api_thin import EmbyApiThin
from utils.net_tools import (ETLP_USER_AGENT, get_redirect_url, realtime_playing_request_sender,
                             update_server_playback_progress, check_miss_runtime_start_sec)
from utils.players import _register_mpv_chapter_data, mpv_player_start, playlist_add_mpv, stop_sec_mpv
from utils.tools import preheat_local_media_paths
from utils.remote_control_client import RemoteControlClient

logger = MyLogger()


class BaseInit:
    def __init__(self, data):
        self.data = data
        self.player_kwargs = {}
        self.playlist_data = {}
        self.playlist_time = {}
        self.playlist_total_sec = {}
        self.emby_thin = EmbyApiThin(data)
        self.playing_feedback_stop_event = threading.Event()
        self.playing_feedback_request_lock = threading.Lock()
        self.playing_feedback_thread = None
        self._remote_control_client = None
        # The remote-control client and the legacy feedback worker are started
        # from more than one playback path.  Serialise their lifecycle so a
        # stop/start overlap cannot create two control clients or clear the
        # stop event while the previous worker is still winding down.
        self._feedback_lifecycle_lock = threading.RLock()


class BaseManager(BaseInit):

    def make_start_sec_correct(self):
        # emby 缺少视频时长时无法储存起播时间
        start_sec, total_sec = self.data['start_sec'], self.data['total_sec']
        if start_sec != 0 or total_sec != 3600 * 24:
            return start_sec
        netloc, item_id, basename = self.data['netloc'], self.data['item_id'], self.data['basename']
        start_sec = check_miss_runtime_start_sec(netloc, item_id, basename)
        logger.info(f'strm: make_start_sec_correct : {start_sec=}')
        return start_sec

    def start_player(self, **kwargs):
        kwargs['start_sec'] = self.make_start_sec_correct() or 0
        try:
            self.player_kwargs = mpv_player_start(**kwargs)
        except FileNotFoundError:
            raise FileNotFoundError(f'player not exists, check config ini file, {kwargs["cmd"][0]}') from None

    def playlist_add(self, eps_data=None):
        limit = configs.raw.getint('playlist', 'item_limit', fallback=-1)
        if limit >= 0:
            self.player_kwargs['limit'] = limit

        self.playlist_data = playlist_add_mpv(
            data=self.data, eps_data=eps_data, **self.player_kwargs)
        # 挂载盘模式下 mpv 切到下一集需要重新打开本地文件，预热前几集让切换
        # 更快，避免切集窗口期过长导致下一集进度漏采。
        if self.data.get('use_strm_local_path'):
            rows = iter(self.playlist_data.values())
            # Preceding episodes may have been inserted before the startup
            # source. Do not warm them at the expense of the next episode.
            next((ep for ep in rows if ep.get('is_start_file')), None)
            next_paths = [ep['media_path'] for ep in rows
                          if ep.get('use_strm_local_path') and ep.get('media_path') and not ep.get('use_strm_cd2_url')]
            if next_paths:
                preheat_local_media_paths(next_paths)

    def update_playlist_time_loop(self):
        try:
            result = stop_sec_mpv(stop_sec_only=False, positions=self.playlist_time, **self.player_kwargs)
            if isinstance(result, tuple):
                self.playlist_time, self.playlist_total_sec = result
            else:
                self.playlist_time = result
        finally:
            self.stop_realtime_playing_feedback()

        # 用播放列表位置兜底：把只有位置、没有对应标题 key 的集数补进来，
        # 保证下一集进度不会因为标题未刷新而丢失。
        mpv = self.player_kwargs.get('mpv')
        if mpv is not None:
            by_pos = getattr(mpv, 'mpv_stop_sec_by_pos', None)
            titles = getattr(mpv, 'mpv_playlist_titles', None)
            if by_pos and titles:
                for pos, stop_sec in by_pos.items():
                    if not stop_sec or not isinstance(pos, int) or not (0 <= pos < len(titles)):
                        continue
                    title = titles[pos]
                    if title and title not in self.playlist_time:
                        self.playlist_time[title] = stop_sec

    def prefetch_next_ep_playback_info(self):
        try:
            played_eps = [self.playlist_data.get(key) for key in self.playlist_time]
            played_eps = sorted([i for i in played_eps if i], key=lambda d: d['order'])
            next_ep = [i for i in self.playlist_data.values() if i['order'] == played_eps[-1]['order'] + 1]
        except Exception:  # not played_eps, movie not order
            return
        if next_ep and next_ep[0].get('total_sec') == 3600 * 24:
            next_ep = next_ep[0]
            logger.info(f'prefetch_next_ep_playback_info {next_ep["basename"]}')
            try:
                self.emby_thin.get_playback_info(next_ep['item_id'], timeout=60)
            except Exception as exc:
                logger.info(f'next episode metadata unavailable: {type(exc).__name__}')

    def update_playback_for_eps(self):
        if not self.playlist_data:
            logger.error(f'skip update progress: playlist_data not found')
            return
        for key, _stop_sec in self.playlist_time.items():
            ep = self.playlist_data.get(key)
            if not ep:
                logger.error(f'skip update progress: {key=} {_stop_sec=} not in playlist_data')
                continue
            if _stop_sec is None or ep.get('_playing_feedback_ended'):
                continue
            try:
                start_sec = ep.get('start_sec') or 0
                _stop_sec = int(_stop_sec)
                if ep.pop('_playing_feedback_started', False):
                    if realtime_playing_request_sender(
                            data=ep, cur_sec=_stop_sec, method='end', is_paused=False):
                        ep['_playing_feedback_ended'] = True
                    else:
                        # Even a short watch or unknown duration needs a final fallback.
                        update_server_playback_progress(stop_sec=_stop_sec, data=ep)
                    continue
                if abs(_stop_sec - int(start_sec)) < 20:
                    logger.info(f"skip update progress, {ep['basename']} start_sec stop_sec too close")
                    continue
                emby_strm_miss_runtime = ep['total_sec'] == 3600 * 24
                mpv_total_sec = self.playlist_total_sec.get(key)
                need_recheck = emby_strm_miss_runtime and bool(
                    not mpv_total_sec or _stop_sec / mpv_total_sec < 0.9)
                if need_recheck:
                    # 注意：仅限启用播放列表时候有这些处理，STRM 缺失 total_sec 时补查播放进度
                    netloc, item_id, basename = ep['netloc'], ep['item_id'], ep['basename']
                    logger.info('strm: fetching playback info')  # emby 也可能补全媒体信息失败，会返回没有 RunTimeTicks 的。
                    _playback_info = self.emby_thin.get_playback_info(
                        item_id, timeout=30)
                    sources = [s for s in _playback_info.get('MediaSources', [])
                               if isinstance(s, dict) and s.get('RunTimeTicks')]
                    # The first row may be a different version. An Emby
                    # MediaSourceId is not interchangeable with its ItemId.
                    selected = ep.get('media_source_id')
                    source = next((s for s in sources if str(s.get('Id')) == str(selected)), None)
                    if source is None and not selected and len(sources) == 1:
                        source = sources[0]
                    _total_sec = source['RunTimeTicks'] // 10 ** 7 if source else 0
                    if source:
                        ep['item_id'] = source.get('ItemId') or item_id
                        logger.info('strm: total_sec found by recheck server data')
                    else:
                        check_miss_runtime_start_sec(netloc, item_id, basename, stop_sec=_stop_sec)
                        logger.info(f'strm: recheck failed, cache start_sec={_stop_sec} | {basename}')

                    total_sec = self.playlist_total_sec.get(key) or _total_sec
                    _skip = True
                    if total_sec:
                        ep['total_sec'] = total_sec
                        if _stop_sec / total_sec > 0.9 or _total_sec:
                            update_server_playback_progress(stop_sec=_stop_sec, data=ep)
                            _skip = False
                    _skip and logger.info(f"skip update progress, {ep['basename']} miss runtime data")
                else:
                    if emby_strm_miss_runtime and mpv_total_sec:
                        ep['total_sec'] = mpv_total_sec
                    update_server_playback_progress(stop_sec=_stop_sec, data=ep)
            except Exception as error:
                # 单集回传失败（网络、数据缺失等）不能中断其余集数的回传。
                logger.error(f'update progress failed, {ep["basename"]=} {_stop_sec=} error={error!r}')
        threading.Thread(target=self.prefetch_next_ep_playback_info, daemon=True).start()


class PrefetchManager(BaseInit):

    @property
    def remote_control_client(self):
        """Expose the active remote-control client instance."""

        return self._remote_control_client

    def start_realtime_playing_feedback(self):
        with self._feedback_lifecycle_lock:
            self.playing_feedback_stop_event.clear()
            # When the independent control session is active it owns all
            # real-time Playing/Progress events.  Avoid sending a second
            # stream through the browser's captured Authorization headers.
            self.start_remote_control()
            if self._remote_control_client is not None:
                return
            if self.playing_feedback_thread and self.playing_feedback_thread.is_alive():
                return
            self.playing_feedback_thread = threading.Thread(
                target=self.realtime_playing_feedback_loop, daemon=True)
            self.playing_feedback_thread.start()

    def stop_realtime_playing_feedback(self):
        with self._feedback_lifecycle_lock:
            # The remote client owns a separate Emby control session.  Send
            # its final Stopped event before joining/closing the ordinary
            # feedback worker so no control session is left behind.
            self.stop_remote_control()
            self.playing_feedback_stop_event.set()
            # 等待正在发送的 Progress 完成；之后所有待发送请求都会因 stop_event 被丢弃。
            with self.playing_feedback_request_lock:
                pass
            thread = self.playing_feedback_thread
            if thread:
                thread.join(timeout=2)
                if not thread.is_alive():
                    self.playing_feedback_thread = None

    def start_remote_control(self):
        """Start optional Emby remote control for the current mpv instance."""

        with self._feedback_lifecycle_lock:
            if self._remote_control_client is not None:
                return self._remote_control_client
            if self.data.get('server') != 'emby':
                return None
            mpv = self.player_kwargs.get('mpv')
            if not mpv:
                return None
            try:
                client = RemoteControlClient(
                    data=self.data, player=mpv,
                    episodes_by_title=self.playlist_data,
                )
                if client.start():
                    self._remote_control_client = client
                return client
            except Exception as exc:
                # Optional control must never prevent ordinary local playback.
                logger.info(f'remote-control unavailable: {str(exc)[:120]}')
                return None

    def stop_remote_control(self):
        with self._feedback_lifecycle_lock:
            client, self._remote_control_client = self._remote_control_client, None
            if client is None:
                return
            try:
                client.stop()
            except Exception as exc:
                logger.info(f'remote-control stop failed: {str(exc)[:120]}')

    def send_realtime_playing_feedback(self, **kwargs):
        with self.playing_feedback_request_lock:
            if self.playing_feedback_stop_event.is_set():
                return False
            return bool(realtime_playing_request_sender(**kwargs))

    def realtime_playing_feedback_loop(self):
        mpv = self.player_kwargs.get('mpv')
        if not mpv or not configs.raw.getboolean('dev', 'playing_feedback_enable', fallback=True):
            return
        feedback_host = configs.raw.get('dev', 'playing_feedback_host', fallback='').strip()
        if feedback_host and not configs.check_str_match(
                self.data['netloc'], 'dev', 'playing_feedback_host', log_by=True):
            return
        if self.data.get('is_strm') and not (
                self.data.get('use_strm_local_path') or self.data.get('mount_disk_mode')):
            logger.info('playing_feedback not support network strm, skip')
            return

        report_interval = max(10, configs.raw.getfloat('dev', 'playing_feedback_interval', fallback=30))
        is_single = not self.playlist_data
        last_key = None
        last_cur_sec = None
        last_is_paused = None
        req_sec = None
        pause_sec = 0
        last_ep = None
        while not self.playing_feedback_stop_event.is_set():
            try:
                key = mpv.command('get_property', 'media-title')
                cur_sec = mpv.command('get_property', 'time-pos')
                is_paused = bool(mpv.command('get_property', 'pause'))
                duration = mpv.command('get_property', 'duration')
                speed = float(mpv.command('get_property', 'speed') or 1)
            except Exception:
                break

            ep = self.data if is_single else self.playlist_data.get(key)
            if key is None or cur_sec is None or not ep:
                time.sleep(1)
                continue
            if duration and ep.get('total_sec') == 3600 * 24:
                ep['total_sec'] = duration

            if key != last_key:
                if last_ep and last_ep.get('_playing_feedback_started') and last_cur_sec is not None:
                    logger.trace(f'updating end last_sec={last_cur_sec} {last_ep["basename"]}')
                    if self.send_realtime_playing_feedback(
                            data=last_ep, cur_sec=last_cur_sec, method='end', is_paused=last_is_paused):
                        last_ep.pop('_playing_feedback_started', None)
                        last_ep['_playing_feedback_ended'] = True
                # Replaying a closed episode starts a new reporting interval.
                ep.pop('_playing_feedback_ended', None)
                if self.send_realtime_playing_feedback(
                        data=ep, cur_sec=cur_sec, method='start', is_paused=is_paused):
                    ep['_playing_feedback_started'] = True
                last_ep = ep
                last_key = key
                req_sec = cur_sec
                last_cur_sec = cur_sec
                last_is_paused = is_paused
                pause_sec = 0
                logger.trace(f'updating start {cur_sec=} {last_ep["basename"]}')
                time.sleep(1)
                continue

            pause_sec = pause_sec + 1 if is_paused else 0
            pause_changed = is_paused != last_is_paused
            after_sec = cur_sec - req_sec
            if pause_changed:
                self.send_realtime_playing_feedback(data=ep, cur_sec=cur_sec, is_paused=is_paused)
                req_sec = cur_sec
            elif pause_sec <= 180 and not (0 <= after_sec < report_interval * speed):
                self.send_realtime_playing_feedback(data=ep, cur_sec=cur_sec, is_paused=is_paused)
                req_sec = cur_sec

            last_cur_sec = cur_sec
            last_is_paused = is_paused
            time.sleep(1)

    def _redirect_playlist(self, mpv):
        """Snapshot the playing entry and queue order without retaining mutable IPC rows."""
        if self.playing_feedback_stop_event.is_set() or self.player_kwargs.get('mpv') is not mpv:
            return None
        rows = mpv.command('get_property', 'playlist')
        if not rows or self.playing_feedback_stop_event.is_set() or self.player_kwargs.get('mpv') is not mpv:
            return None
        playing = [i for i, row in enumerate(rows) if row.get('playing')]
        if len(playing) != 1 or any(row.get('current') and not row.get('playing') for row in rows):
            return None
        return playing[0], tuple((row.get('id'), row['filename']) for row in rows)

    def _redirect_candidate(self, mpv, key, next_key):
        """Capture the same Emby pair, command and mpv queue on both sides of a slow lookup."""
        ep, next_ep = self.playlist_data.get(key), self.playlist_data.get(next_key)
        if (not ep or not next_ep or ep.get('use_strm_cd2_url') or next_ep.get('use_strm_cd2_url')
                or getattr(mpv, '_etlp_positions_ready', True) is False):
            return None
        current_url = ep.get('redirect_url') or ep['media_path']
        if ep.get('is_start_file'):
            current_url = getattr(mpv, '_etlp_startup_media_path', None) or self.data['stream_url']
        url = next_ep.get('stream_url', '')
        if (not current_url.startswith(('http://', 'https://')) or not url.startswith(('http://', 'https://'))
                or url != next_ep.get('media_path') or url == current_url):
            return None
        template = tuple(next_ep.get('mpv_cmd') or ())
        if (len(template) not in (4, 5) or template[:3] != ('loadfile', url, 'append')
                or (len(template) == 5 and str(template[3]) != '-1') or not isinstance(template[-1], str)):
            return None
        before = self._redirect_playlist(mpv)
        if not before:
            return None
        current, rows = before
        titles = getattr(mpv, 'mpv_playlist_titles', None)
        if (current + 1 >= len(rows) or rows[current][1] != current_url or rows[current + 1][1] != url
                or (titles and list(titles[current:current + 2]) != [key, next_key])):
            return None
        media = tuple((item.get('item_id'), item.get('media_source_id')) for item in (ep, next_ep))
        return before, template, media

    def _replace_redirect(self, mpv, before, command, next_ep):
        current, rows = before
        index = current + 1
        modern = len(command) == 5
        if modern:
            command[2:4] = ['insert-at', str(index)]

        # Only titles are reliable while an extra item is in the playlist.
        mpv._etlp_positions_ready = False
        mpv._etlp_playlist_epoch = object()
        expected = None
        try:
            result = mpv.command(*command)
            loaded = self._redirect_playlist(mpv)
            if not loaded or loaded[0] != current or len(loaded[1]) != len(rows) + 1:
                return
            slot = index if modern else len(rows)
            added = loaded[1][slot]
            if added[1] != command[1] or loaded[1][:slot] + loaded[1][slot + 1:] != rows:
                return
            if isinstance(result, dict) and result.get('playlist_entry_id', added[0]) != added[0]:
                return
            if not modern:
                mpv.command('playlist-move', slot, index)
                if self._redirect_playlist(mpv) != (current, rows[:index] + (added,) + rows[index:]):
                    return
            expected = rows[:index] + (added,) + rows[index + 1:]
            mpv.command('playlist-remove', index + 1)
        finally:
            final = self._redirect_playlist(mpv)
            if final and final[1] in (rows, expected):
                if final[1] == expected:
                    next_ep['redirect_url'] = command[1]
                    _register_mpv_chapter_data(mpv, next_ep, command[1])
                mpv._etlp_positions_ready = True

    def redirect_next_ep_loop(self):
        mpv = self.player_kwargs.get('mpv')
        if not mpv or len(self.playlist_data) < 2 or self.data.get('use_strm_cd2_url'):
            return
        host = self.data.get('_redirect_check_host') or urllib.parse.urlparse(self.data['stream_url']).netloc
        if not configs.check_str_match(host, 'dev', 'redirect_check_host', log=False):
            return
        prefix = ''
        if configs.check_str_match(self.data['netloc'], 'dev', 'stream_prefix', log=False):
            prefix = configs.ini_str_split('dev', 'stream_prefix')[0].strip('/')
        keys = tuple(self.playlist_data)
        start = next((i for i, key in enumerate(keys) if self.playlist_data[key].get('is_start_file')), 0)
        following = dict(zip(keys[start:], keys[start + 1:]))
        done = set()
        while not self.playing_feedback_stop_event.is_set():
            for key, stop_sec in self.playlist_time.copy().items():
                if not stop_sec or key in done or key not in following:
                    continue
                total = self.playlist_data.get(key, {}).get('total_sec')
                if not total or (total != 86400 and stop_sec < total * 0.5):
                    continue
                next_key = following[key]
                try:
                    candidate = self._redirect_candidate(mpv, key, next_key)
                    if not candidate:
                        continue
                    done.add(key)
                    before, template, _ = candidate
                    url = template[1]
                    wrapper = prefix if url.startswith(prefix) else ''
                    source = url[len(wrapper):]
                    if not source.startswith(('http://', 'https://')):
                        continue
                    resolved = get_redirect_url(source, follow_redirect=True)
                    if (self.playing_feedback_stop_event.is_set() or resolved == source
                            or not resolved.startswith(('http://', 'https://'))):
                        continue
                    target = wrapper + resolved
                    if (any(path == target for _, path in before[1])
                            or self._redirect_candidate(mpv, key, next_key) != candidate):
                        continue
                    command = list(template)
                    command[1] = target
                    if not wrapper:
                        command[-1] = ','.join(filter(None, (command[-1], 'user-agent=' + ETLP_USER_AGENT)))
                    self._replace_redirect(mpv, before, command, self.playlist_data[next_key])
                except Exception as exc:
                    logger.info(f'redirect_next_ep: stopped error_type={type(exc).__name__}')
                    return
            self.playing_feedback_stop_event.wait(5)

    def prefetch_next_ep_loop(self):
        threshold = configs.raw.getfloat('playlist', 'prefetch_percent', fallback=100)
        if not 0 <= threshold < 100 or len(self.playlist_data) < 2:
            return
        hosts = configs.raw.get('playlist', 'prefetch_host', fallback='').strip()
        if not hosts:
            return
        prefixes = tuple(configs.ini_str_split('playlist', 'prefetch_path'))
        # Track requests per playback. Reopening a series must not inherit a
        # completed prefetch or progress from the previous mpv process.
        following = dict(zip(self.playlist_data, list(self.playlist_data.values())[1:]))
        done = set()
        while not self.playing_feedback_stop_event.is_set():
            for key, stop_sec in self.playlist_time.copy().items():
                if not stop_sec or key in done or key not in following:
                    continue
                ep, next_ep = self.playlist_data[key], following[key]
                if not ep['media_path'].startswith(('https://', 'http://')):
                    continue
                if not configs.check_str_match(ep['netloc'], 'playlist', 'prefetch_host', log_by=False):
                    continue
                if prefixes and not any(part in ep['file_path'] for part in prefixes):
                    continue
                total_sec = ep['total_sec']
                if total_sec == 86400:
                    try:
                        total_sec = self.player_kwargs['mpv'].duration
                    except Exception:
                        continue
                if not total_sec or stop_sec * 100 <= threshold * total_sec:
                    continue
                url = next_ep.get('stream_url') or ''
                if not url.startswith(('http://', 'https://')):
                    continue
                done.add(key)
                for start, end in ((0, 0.08), (0.98, 1)):
                    threading.Thread(
                        target=prefetch_http_range, args=(url, start, end),
                        kwargs={'size': next_ep.get('size') or None}, daemon=True).start()
            self.playing_feedback_stop_event.wait(5)


class PlayerManager(BaseManager, PrefetchManager):

    def playlist_add(self, eps_data=None):
        super().playlist_add(eps_data=eps_data)
        threading.Thread(target=self.prefetch_next_ep_loop, daemon=True).start()
        threading.Thread(target=self.redirect_next_ep_loop, daemon=True).start()
        self.start_realtime_playing_feedback()
