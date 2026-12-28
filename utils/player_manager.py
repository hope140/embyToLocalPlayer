import threading
import time
import urllib.parse

from utils.configs import configs, MyLogger
from utils.prefetch import prefetch_http_range
from utils.emby_api_thin import EmbyApiThin
from utils.net_tools import (get_redirect_url, realtime_playing_request_sender,
                             update_server_playback_progress, check_miss_runtime_start_sec)
from utils.players import mpv_player_start, playlist_add_mpv, stop_sec_mpv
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
                          if ep.get('use_strm_local_path') and ep.get('media_path')]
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

    def redirect_next_ep_loop(self):
        mpv = self.player_kwargs.get('mpv')
        stream_netloc = urllib.parse.urlparse(self.data['stream_url']).netloc
        if not mpv or not configs.check_str_match(stream_netloc, 'dev', 'redirect_check_host', log=False):
            return
        if len(self.playlist_data) == 1:
            return

        done_list = []
        while not self.playing_feedback_stop_event.is_set():
            for key, stop_sec in self.playlist_time.copy().items():
                ep = self.playlist_data.get(key)
                if not ep:
                    continue
                if not ep['media_path'].startswith('http'):
                    return
                if not key or not stop_sec or key in done_list:
                    continue
                if stop_sec / ep['total_sec'] < 0.5 and ep['total_sec'] != 86400:
                    continue
                # mix_sO 可能造成 index 重复
                # next_ep = [e for e in self.playlist_data.values() if e['index'] == ep['index'] + 1]
                # 字典目前保持插入顺序
                # playlist_data 条目数量可能大于实际数量。(目前 mpv 不会)
                list_playlist_data = list(self.playlist_data.values())
                if ep == list_playlist_data[-1]:
                    break
                start_file_index = next((i for i, row in enumerate(list_playlist_data)
                                         if row.get('is_start_file')), 0)
                next_ep_index = list_playlist_data.index(ep) + 1
                if next_ep_index <= start_file_index:
                    logger.info(f'redirect_next_ep: not support pre ep, skip {next_ep_index}')
                    done_list.append(key)
                    continue
                next_ep_key = list(self.playlist_data.keys())[next_ep_index]
                next_ep = list_playlist_data[next_ep_index]
                try:
                    playlist = mpv.command('get_property', 'playlist')
                except Exception:
                    logger.info('redirect_next_ep: mpv exception found, exit')
                    return
                ne_url = next_ep['stream_url']
                cu_url = ep['stream_url']
                cu_re_url = self.data['stream_url'] if ep['file_path'] == self.data['file_path'] \
                    else ep.get('redirect_url', '')
                cu_mpv_list = [i for i in playlist if i.get('playing')
                               and i['filename'] in (cu_url, cu_re_url)]
                if not cu_mpv_list:
                    logger.info('redirect_next_ep: mpv cur playing filename not match playlist_data, may need check')
                    # 可能是起播时，集进度超50，在未获取重定向就进入下一集了。导致 stop_sec_dict 有未完成的条目，未进入 done_list。
                    done_list.append(key)
                    continue
                cu_mpv_index = playlist.index(cu_mpv_list[0])
                if cu_mpv_index == (len(playlist) - 1):
                    return
                if playlist[cu_mpv_index + 1]['filename'] != ne_url:
                    logger.info('redirect_next_ep: mpv next filename not match playlist_data, may need check')
                    continue
                mpv_cmd = next_ep.get('mpv_cmd')
                if not mpv_cmd:
                    continue
                if configs.check_str_match(self.data['netloc'], 'dev', 'stream_prefix', log=False):
                    stream_prefix = configs.ini_str_split('dev', 'stream_prefix')[0].strip('/')
                    ne_re_url = get_redirect_url(ne_url.replace(stream_prefix, ''), follow_redirect=True)
                    ne_re_url = f'{stream_prefix}{ne_re_url}'
                else:
                    ne_re_url = get_redirect_url(ne_url, follow_redirect=True)
                mpv_cmd[1] = ne_re_url
                try:
                    mpv.command(*mpv_cmd)
                    mpv.command('playlist-move', len(playlist), cu_mpv_index + 1)
                    mpv.command('playlist-remove', cu_mpv_index + 2)
                except Exception:
                    logger.info('redirect_next_ep: mpv exception found, exit')
                    return
                self.playlist_data[next_ep_key]['redirect_url'] = ne_re_url
                done_list.append(key)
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
