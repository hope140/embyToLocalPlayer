import json
import math
import os.path
import platform
import re
import subprocess
import threading
import time
import urllib.parse
from numbers import Real

from utils.configs import configs, MyLogger
from utils.data_parser import list_episodes, prepare_cd2_episode
from utils.net_tools import ETLP_USER_AGENT, cache_sub_file
from utils.python_mpv_jsonipc import MPV, MPVError
from utils.tools import activate_window_by_pid, is_mpvnet

logger = MyLogger()
pipe_port_stack = list(reversed(range(25)))
mpv_play_speed = {}
_intro_offsets = {}


def _ipc_key_name(value):
    return ''.join(char for char in str(value).casefold() if char.isalnum())


# The IPC debug message is an optional diagnostic channel.  Keep only fields
# useful for playlist presentation/progress inspection; paths, commands and
# server/session identity are deliberately not part of its contract.
_IPC_SAFE_KEYS = frozenset(_ipc_key_name(key) for key in (
    'basename', 'media_basename', 'media_title', 'title', 'order', 'index',
    'total_sec', 'start_sec', 'stop_sec', 'size', 'intro_start', 'intro_end',
    'sub_inner_idx', 'is_start_file', 'season_number', 'episode_number',
    'container', 'codec', 'language',
))
_IPC_BLOCKED_KEYS = frozenset(_ipc_key_name(key) for key in (
    'api_key', 'token', 'access_token', 'refresh_token', 'headers',
    'authorization', 'cookie', 'x-emby-token', 'x-plex-token',
    'play_session_id', 'item_id',
    'media_source_id', 'device_id', 'user_id', 'stream_url', 'sub_file',
    'file_path', 'media_path', 'source_path', 'strm_cd2_local_path',
    '_cd2_fallback_url', 'mpv_cmd', 'options', 'command', 'cmd', 'url', 'uri', 'path',
))
_IPC_SENSITIVE_QUERY_KEYS = frozenset(_ipc_key_name(key) for key in (
    'api_key', 'token', 'access_token', 'refresh_token', 'x-emby-token',
    'x-plex-token', 'authorization', 'cookie', 'play_session_id',
))
_IPC_URL_RE = re.compile(r'https?://[^\s<>"\']+', re.IGNORECASE)
_IPC_BEARER_RE = re.compile(r'(?i)\bBearer\s+[^\s&;,<>"\']+')
_IPC_COOKIE_RE = re.compile(r'(?i)\bCookie\s*:\s*[^\r\n]+')
_IPC_ASSIGNMENT_RE = re.compile(
    r'(?i)(\b(?:api[_-]?key|token|access[_-]?token|refresh[_-]?token|'
    r'x[-_]?emby[-_]?token|x[-_]?plex[-_]?token|authorization|cookie|'
    r'play[_-]?session[_-]?id)\b\s*[:=]\s*)[^&\s,;<>"\']+'
)


def _redact_ipc_url(url):
    """Drop credential/session query parameters from one URL string."""

    try:
        parsed = urllib.parse.urlsplit(url)
        pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        safe_pairs = [
            (key, value) for key, value in pairs
            if _ipc_key_name(key) not in _IPC_SENSITIVE_QUERY_KEYS
        ]
        # Credentials in a URL authority and fragments are not useful to the
        # diagnostic channel either, so omit them as well.
        netloc = parsed.netloc
        if parsed.username or parsed.password:
            host = parsed.hostname or ''
            try:
                port = parsed.port
            except ValueError:
                port = None
            netloc = f'[{host}]' if ':' in host and not host.startswith('[') else host
            if port is not None:
                netloc = f'{netloc}:{port}'
        return urllib.parse.urlunsplit((
            parsed.scheme, netloc, parsed.path,
            urllib.parse.urlencode(safe_pairs, doseq=True), '',
        ))
    except (TypeError, ValueError):
        return url


def _redact_ipc_string(value):
    text = str(value)

    def replace_url(match):
        raw_url = match.group(0)
        suffix = ''
        while raw_url and raw_url[-1] in '.,;)]}':
            suffix = raw_url[-1] + suffix
            raw_url = raw_url[:-1]
        return _redact_ipc_url(raw_url) + suffix

    text = _IPC_URL_RE.sub(replace_url, text)
    text = _IPC_COOKIE_RE.sub('<redacted>', text)
    text = _IPC_BEARER_RE.sub('<redacted>', text)
    return _IPC_ASSIGNMENT_RE.sub('<redacted>', text)


def _redact_ipc_value(value, *, allow_dynamic_keys=False):
    if isinstance(value, dict):
        return _redact_ipc_mapping(value, allow_dynamic_keys=allow_dynamic_keys)
    if isinstance(value, (list, tuple)):
        result = []
        for item in value:
            if isinstance(item, (dict, list, tuple)):
                result.append(_redact_ipc_value(item, allow_dynamic_keys=False))
            elif isinstance(item, (str, int, float, bool)) or item is None:
                result.append(_redact_ipc_value(item))
        return result
    if isinstance(value, str):
        return _redact_ipc_string(value)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return None


def _redact_ipc_mapping(value, *, allow_dynamic_keys=False):
    result = {}
    for key, item in value.items():
        normalized_key = _ipc_key_name(key)
        if normalized_key in _IPC_BLOCKED_KEYS:
            continue
        if normalized_key in _IPC_SAFE_KEYS:
            result[str(key)] = _redact_ipc_value(item, allow_dynamic_keys=False)
            continue
        if isinstance(item, dict):
            nested = _redact_ipc_mapping(item, allow_dynamic_keys=False)
            if nested:
                safe_key = _redact_ipc_string(key)
                if safe_key and _ipc_key_name(safe_key) not in _IPC_BLOCKED_KEYS:
                    result[safe_key] = nested
            continue
        if isinstance(item, (list, tuple)):
            nested = _redact_ipc_value(item, allow_dynamic_keys=False)
            if nested:
                safe_key = _redact_ipc_string(key)
                if safe_key and _ipc_key_name(safe_key) not in _IPC_BLOCKED_KEYS:
                    result[safe_key] = nested
    return result


def redact_playlist_data_for_ipc(playlist_data):
    """Return a JSON-safe, credential-free playlist diagnostic payload.

    Episode-map keys remain available for the optional mpv diagnostic script,
    while each episode object is reduced to presentation/progress fields.
    Unknown nested containers are traversed only to retain safe fields; path,
    command and identity fields are never copied through.
    """

    if isinstance(playlist_data, dict):
        return _redact_ipc_mapping(playlist_data, allow_dynamic_keys=True)
    return _redact_ipc_value(playlist_data)


def prepare_subtitle(sub_file, data=None):
    if sub_file and data and data.get('use_strm_local_path') and configs.raw.getboolean(
            'dev', 'strm_local_subtitle_cache', fallback=True):
        return cache_sub_file(sub_file)
    return sub_file


def get_mpv_snapshot(mpv):
    """Read the small, stable property set used by remote playback control.

    mpv exposes these properties through the existing JSON IPC
    wrapper.  Keeping the reads in one helper also gives the optional
    remote-control client a narrow seam for fake players in tests.
    """

    if not mpv:
        return None
    try:
        position = mpv.command('get_property', 'time-pos')
        paused = mpv.command('get_property', 'pause')
        duration = mpv.command('get_property', 'duration')
        media_title = mpv.command('get_property', 'media-title')
    except Exception:
        return None
    if isinstance(paused, str):
        paused = paused.strip().lower() in ('1', 'true', 'yes', 'on')
    else:
        paused = bool(paused)
    try:
        playback_rate = float(mpv.command('get_property', 'speed') or 1.0)
    except Exception:
        playback_rate = 1.0
    if not playback_rate > 0:
        playback_rate = 1.0
    try:
        raw_buffering = mpv.command('get_property', 'paused-for-cache')
    except Exception:
        raw_buffering = False
    if isinstance(raw_buffering, str):
        is_buffering = raw_buffering.strip().lower() in ('1', 'true', 'yes', 'on')
    else:
        is_buffering = bool(raw_buffering)
    try:
        position = float(position) if position is not None else None
    except (TypeError, ValueError):
        position = None
    try:
        duration = float(duration) if duration is not None else None
    except (TypeError, ValueError):
        duration = None
    if position is None:
        return None
    return {
        'position_sec': max(0.0, position),
        'is_paused': paused,
        'duration_sec': max(0.0, duration) if duration is not None else None,
        'media_title': media_title,
        'playback_rate': playback_rate,
        'is_buffering': is_buffering,
    }


def mpv_set_pause(mpv, paused):
    """Set pause state on the current mpv instance."""

    if not mpv:
        return False
    try:
        mpv.command('set_property', 'pause', bool(paused))
        return True
    except Exception:
        return False


def mpv_seek(mpv, position_sec, *, exact=False):
    """Seek to an absolute position on the current mpv instance."""

    if not mpv:
        return False
    try:
        position_sec = max(0.0, float(position_sec))
    except (TypeError, ValueError):
        return False
    try:
        # Real-time acknowledgments check the observed position after seeking.
        mpv.command('seek', position_sec, 'absolute+exact' if exact else 'absolute')
        return True
    except Exception:
        return False


def mpv_set_speed(mpv, speed):
    """Set playback speed on the current mpv instance."""

    if not mpv:
        return False
    try:
        speed = float(speed)
    except (TypeError, ValueError):
        return False
    if not (0.25 <= speed <= 4.0):
        return False
    try:
        mpv.command('set_property', 'speed', speed)
        return True
    except Exception:
        return False


def mpv_display_message(mpv, message, duration_ms=5000):
    """Display a short remote message using mpv's OSD."""

    if not mpv or message is None:
        return False
    try:
        mpv.command('show-text', str(message), int(duration_ms))
        return True
    except Exception:
        return False


def _mpv_path_key(path):
    """Return the identity key used by the per-mpv chapter registry."""

    if not isinstance(path, (str, os.PathLike)):
        return None
    try:
        path = os.fspath(path)
    except TypeError:
        return None
    if not path or isinstance(path, bytes):
        return None
    # Gateway URLs are opaque and must remain byte-for-byte keys.  Normalizing
    # them could change a nonce or its query string; local paths need the
    # canonical form mpv reports through its ``path`` property.
    if path.casefold().startswith(('http://', 'https://')):
        return path
    try:
        return os.path.normcase(os.path.abspath(os.path.normpath(path)))
    except (TypeError, ValueError, OSError):
        return None


def _valid_chapter_time(value):
    if isinstance(value, bool) or not isinstance(value, Real):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return value


def _chapters_for_mpv_data(data):
    """Return safe chapter-list data, including the legacy intro fallback."""

    if not isinstance(data, dict):
        return []

    raw_chapters = data.get('chapters')
    result = []
    if isinstance(raw_chapters, (list, tuple)):
        for index, chapter in enumerate(raw_chapters, 1):
            if not isinstance(chapter, dict):
                continue
            chapter_time = _valid_chapter_time(chapter.get('time'))
            if chapter_time is None:
                continue
            title = chapter.get('title')
            title = title.strip() if isinstance(title, str) else ''
            result.append({'title': title or f'Chapter {index}', 'time': chapter_time})
        result.sort(key=lambda chapter: chapter['time'])
    if result:
        return result

    intro_start = _valid_chapter_time(data.get('intro_start'))
    intro_end = _valid_chapter_time(data.get('intro_end'))
    if intro_start is not None and intro_end is not None and intro_end > intro_start:
        return [
            {'title': 'Opening', 'time': intro_start},
            {'title': 'Main', 'time': intro_end},
        ]
    return []


def _mpv_chapter_state(mpv):
    """Get lazily-created per-instance chapter state without global keys."""

    registry = getattr(mpv, '_etlp_chapters_by_path', None)
    if not isinstance(registry, dict):
        registry = {}
        setattr(mpv, '_etlp_chapters_by_path', registry)
    lock = getattr(mpv, '_etlp_chapters_lock', None)
    if lock is None:
        lock = threading.RLock()
        setattr(mpv, '_etlp_chapters_lock', lock)
    return registry, lock


def _intro_key(data):
    info = data.get('main_ep_info') or {}
    key = (data.get('netloc'), data.get('user_id'),
           data.get('SeriesId') or info.get('SeriesId'),
           data.get('SeasonId') or info.get('SeasonId'))
    return key if all(key) else None


def _remember_intro(mpv, event):
    # Only an explicit mpv script-message can teach ETLP an offset. Never
    # infer one from a seek, resume position, or another user's session.
    args = event.get('args') or []
    if len(args) != 2 or args[0] != 'intro-start-sec':
        return
    try:
        seconds = float(args[1])
        path = _mpv_path_key(mpv.command('get_property', 'path'))
        registry, lock = _mpv_chapter_state(mpv)
        with lock:
            key = registry.get(path, {}).get('intro_key')
        if not key or not math.isfinite(seconds):
            return
        if seconds == 0:
            _intro_offsets.pop(key, None)
        elif 0 < seconds < float(mpv.command('get_property', 'duration') or 0):
            _intro_offsets[key] = seconds
    except (ValueError, TypeError, OSError, MPVError):
        return


def _apply_remembered_intro(mpv, *, startup_elapsed=0):
    if not _intro_offsets:
        return
    try:
        path = _mpv_path_key(mpv.command('get_property', 'path'))
        registry, lock = _mpv_chapter_state(mpv)
        with lock:
            entry = registry.get(path, {})
            seconds = _intro_offsets.get(entry.get('intro_key'))
            if not seconds or entry.get('resume') or entry.get('chapters'):
                return
        if mpv.command('get_property', 'chapter-list'):
            return
        duration = mpv.command('get_property', 'duration')
        position = mpv.command('get_property', 'time-pos')
        # The first file may have played while the IPC pipe was connecting.
        # Later file-loaded callbacks keep their original one-second window.
        window = max(1.0, startup_elapsed + 0.1)
        if (duration and seconds < duration and position is not None and 0 <= position < min(window, seconds)
                and _mpv_path_key(mpv.command('get_property', 'path')) == path):
            mpv.command('seek', seconds, 'absolute')
            mpv.command('script-message', 'etlp-intro-cached', str(seconds))
    except (ValueError, TypeError, OSError, MPVError):
        logger.info('mpv intro offset unavailable')


def _register_mpv_chapter_data(mpv, data, *paths):
    """Register one episode by every path that may be sent to mpv."""

    if not mpv or not isinstance(data, dict):
        return
    chapter_list = _chapters_for_mpv_data(data)
    item_id = data.get('item_id')
    item_id = str(item_id) if item_id is not None else ''
    candidates = list(paths)
    candidates.append(data.get('media_path'))
    registry, lock = _mpv_chapter_state(mpv)
    with lock:
        for path in candidates:
            key = _mpv_path_key(path)
            if key is None:
                continue
            registry[key] = {
                'item_id': item_id,
                'intro_key': _intro_key(data),
                'resume': bool(data.get('start_sec')),
                'chapters': [chapter.copy() for chapter in chapter_list],
            }


def _lookup_mpv_chapter_data(mpv, path):
    key = _mpv_path_key(path)
    if key is None:
        return []
    registry, lock = _mpv_chapter_state(mpv)
    with lock:
        entry = registry.get(key) or {}
        return [chapter.copy() for chapter in entry.get('chapters', [])]


def _inject_mpv_chapters(mpv, path=None):
    """Inject registered chapters only when the loaded file has none."""

    if not mpv:
        return False
    try:
        if path is None:
            path = mpv.command('get_property', 'path')
        chapters = _lookup_mpv_chapter_data(mpv, path)
        if not chapters:
            return False
        native_chapters = mpv.command('get_property', 'chapter-list')
        if native_chapters:
            return False
        # A fast playlist transition can happen between the path lookup and
        # the write.  Verify the identity again immediately before mutating
        # mpv so a stale file-loaded callback cannot decorate another item.
        checked_path = mpv.command('get_property', 'path')
        checked_key = _mpv_path_key(checked_path)
        path_key = _mpv_path_key(path)
        if checked_key is None or path_key is None or checked_key != path_key:
            return False
        mpv.command('set_property', 'chapter-list', chapters)
        return True
    except Exception:
        # MPVError, BrokenPipeError and a closed IPC socket all mean that this
        # best-effort decoration should stop quietly with a fixed diagnostic.
        logger.info('mpv chapter injection skipped: IPC unavailable')
        return False


def _ensure_mpv_chapter_listener(mpv):
    """Bind one file-loaded listener to this IPC instance."""

    if not mpv:
        return
    if getattr(mpv, '_etlp_chapters_listener_bound', False) is True:
        return
    # An event can arrive as soon as the callback is bound.  Create the shared
    # registry first so it cannot race with startup/playlist registration.
    _mpv_chapter_state(mpv)

    def on_file_loaded(_event_data):
        _inject_mpv_chapters(mpv)
        _apply_remembered_intro(mpv)

    try:
        mpv.on_event('file-loaded')(on_file_loaded)
        mpv.on_event('client-message')(lambda event: _remember_intro(mpv, event))
    except Exception:
        return
    setattr(mpv, '_etlp_chapters_listener_bound', True)


# *_player_start 返回获取播放时间等操作所需参数字典
# stop_sec_* 接收字典参数

def _next_mpv_pipe():
    num = pipe_port_stack.pop()
    pipe_port_stack.insert(0, num)
    return 'pipe_name' + chr(65 + num)


def init_player_instance(function, **kwargs):
    init_times = 1
    player = None
    while init_times <= 5:
        try:
            time.sleep(1)
            player = function(**kwargs)
            break
        except Exception as e:
            logger.error(f'{str(e)[:40]} init_player: {init_times=}')
            if function is MPV:
                logger.error('may need set or unset static pipe -> dev[mpv_input_ipc_server] = <pipe_path>.'
                             '\nstatic pipe required by some lua script, but not support multi mpv instance')
            init_times += 1
    return player


def mpv_player_start(cmd, start_sec=None, sub_file=None, media_title=None, get_stop_sec=True, mount_disk_mode=None,
                     data=None):
    sub_file = prepare_subtitle(sub_file, data)
    if sub_file and data and data.get('use_strm_local_path'):
        data['sub_file'] = sub_file
    # Keep the exact startup path: list_episodes may later derive a fresh
    # gateway nonce for the same item, while mpv is still opening this one.
    startup_media_path = cmd[1] if isinstance(cmd, (list, tuple)) and len(cmd) > 1 else None
    mpvnet = is_mpvnet(cmd[0])
    pipe_name = _next_mpv_pipe()
    cmd_pipe = fr'\\.\pipe\{pipe_name}' if os.name == 'nt' else f'/tmp/{pipe_name}.pipe'
    if conf_pipe := configs.raw.get('dev', 'mpv_input_ipc_server', fallback=''):
        if os.name == 'nt':
            pipe_name = conf_pipe.replace(r'\\.\pipe', '').strip('/\\').replace('/', '\\')
            cmd_pipe = fr'\\.\pipe\{pipe_name}'
        else:
            pipe_name = conf_pipe
            cmd_pipe = conf_pipe if conf_pipe.startswith('/') else f'/tmp/{pipe_name}'
        logger.warn(f'mpv static pipe found, not support multi instance: {cmd_pipe=}')
    else:
        pipe_name = pipe_name if os.name == 'nt' else cmd_pipe
    osd_title = '${path}' if mount_disk_mode else media_title
    if sub_inner_idx := data.get('sub_inner_idx'):
        cmd.append(f'--sid={sub_inner_idx}')
    if sub_file and not mpvnet:
        cmd.append(f'--sub-files-toggle={sub_file}')
    cmd.append(f'--force-media-title={media_title}')
    cmd.append(f'--osd-playing-msg={osd_title}')
    # mpv.net has its own folder loader, including builds whose libmpv
    # predates autocreate-playlist. Only ETLP should populate the queue.
    cmd.append('--auto-load-folder=no' if mpvnet else '--autocreate-playlist=no')
    # Windows pseudo-GUI can keep IPC alive with no current file. Finish the
    # managed playlist so that ETLP can send Stopped and release its lease.
    cmd.append('--idle=once')
    # CloudDrive2 gateway playback already opens a local HTTP-backed media
    # request. Showing the window before that request has produced a long
    # black startup window and can race ModernX's idle/show-hide bindings.
    # Keep the historical eager-window behavior for ordinary remote HTTP
    # playback, where it is still useful.
    if not mount_disk_mode and not data.get('use_strm_cd2_url'):
        cmd.append('--force-window=immediate')
        if proxy := configs.player_proxy:
            cmd.append(f'--http-proxy=http://{proxy}')
    elif not mount_disk_mode and (proxy := configs.player_proxy):
        cmd.append(f'--http-proxy=http://{proxy}')
    if start_sec is not None:
        cmd.append(f'--start={start_sec}')
    if platform.system() == 'Darwin':
        cmd.append('--focus-on=open')
    cmd.append(fr'--input-ipc-server={cmd_pipe}')
    cmd.append('--script-opts-append=autoload-disabled=yes')
    if configs.fullscreen:
        cmd.append('--fullscreen=yes')
    if configs.disable_audio:
        cmd.append('--no-audio')
        # cmd.append('--no-video')
    # Some destinations bind a signed URL to the agent used during lookup.
    # Scope the override to this file so later playlist entries keep their own.
    if (not mpvnet and not mount_disk_mode and not data.get('use_strm_cd2_url')
            and isinstance(startup_media_path, str) and startup_media_path.startswith(('http://', 'https://'))
            and startup_media_path == data.get('redirect_url') == data.get('stream_url') == data.get('media_path')):
        cmd = [cmd[0], '--{', f'--user-agent={ETLP_USER_AGENT}', startup_media_path, '--}', *cmd[2:]]
    logger.info(f'mpv startup mpvnet={mpvnet} argument_count={len(cmd) - 1}')
    started_at = time.monotonic()
    player = subprocess.Popen(cmd, env=os.environ)
    activate_window_by_pid(player.pid)

    mpv = init_player_instance(MPV, start_mpv=False, ipc_socket=pipe_name)
    if not mpv:
        # Losing IPC must not release the playback lease while mpv is running.
        if not get_stop_sec:
            return
        player.wait()
        return {'mpv': None}
    if sub_file and mpvnet:
        _cmd = ['sub-add', sub_file]
        mpv.command(*_cmd)
    # The startup gateway URL may differ from the playlist lookup.
    mpv._etlp_startup_media_path = startup_media_path
    _ensure_mpv_chapter_listener(mpv)
    _register_mpv_chapter_data(mpv, dict(data, start_sec=start_sec or data.get('start_sec')), startup_media_path)
    _inject_mpv_chapters(mpv, startup_media_path)
    _apply_remembered_intro(mpv, startup_elapsed=time.monotonic() - started_at)

    if speed := mpv_play_speed.get(media_title):
        try:
            mpv.command('set_property', 'speed', speed)
        except (OSError, MPVError):
            logger.info('mpv IPC closed before restoring playback speed')
    if not get_stop_sec:
        return
    mpv.command('script-message', 'etlp-cmd-pipe', cmd_pipe)
    mpv.is_mpvnet = mpvnet
    return dict(mpv=mpv)


_MPV_PLAYLIST_START_TIMEOUT_SECONDS = 10.0
_MPV_PLAYLIST_START_POLL_SECONDS = 0.1


def _paused_mpv_video_ready(mpv):
    """A stationary clock is usable only with a configured video output on the startup file."""
    def read(name):
        return mpv.command('get_property', name)

    try:
        expected = _mpv_path_key(getattr(mpv, '_etlp_startup_media_path', None))
        if expected is None or read('pause') is not True or _mpv_path_key(read('path')) != expected:
            return False
        if any(read(name) is not False for name in ('idle-active', 'seeking', 'paused-for-cache')):
            return False
        if read('vo-configured') is not True:
            return False
        output = read('video-out-params')
        if not isinstance(output, dict) or not all(type(output.get(k)) is int and output[k] > 0 for k in ('w', 'h')):
            return False
        return read('pause') is True and _mpv_path_key(read('path')) == expected
    except Exception:
        # Missing optional properties must not prevent normal playback startup.
        return False


def _wait_for_mpv_playback_start(mpv, timeout=None):
    """Wait for playback progress or a verified, already loaded paused video."""

    if timeout is None:
        timeout = _MPV_PLAYLIST_START_TIMEOUT_SECONDS
    deadline = time.monotonic() + max(0.0, float(timeout))
    last_position = None
    previous_valid = False
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        try:
            position = mpv.command('get_property', 'time-pos')
        except (OSError, MPVError):
            return False
        valid = isinstance(position, Real) and not isinstance(position, bool) and math.isfinite(position)
        if valid:
            position = float(position)
            if last_position is not None and position != last_position:
                return True
            if previous_valid and position >= 0 and _paused_mpv_video_ready(mpv):
                return time.monotonic() < deadline
            last_position = position
        previous_valid = valid
        time.sleep(min(_MPV_PLAYLIST_START_POLL_SECONDS, remaining))


def _mpv_queue(data, episodes):
    """Keep the startup title, disambiguating other entries used as IPC keys."""
    for field in ('media_source_id', 'item_id', 'file_path', 'media_path', 'basename'):
        value = data.get(field)
        if value is None or value == '':
            continue
        current = next((i for i, ep in enumerate(episodes)
                        if str(ep.get(field)) == str(value)), None)
        if current is None:
            # A stale queue must never substitute another version or file.
            logger.info('mpv playlist disabled: startup item not found')
            episodes = [data]
            current = 0
        break
    else:
        episodes, current = [data], 0

    queue = [ep.copy() for ep in episodes]
    title = data['media_title']
    queue[current]['media_title'] = title
    used = {title}
    for index, ep in enumerate(queue):
        ep['is_start_file'] = index == current
        if index == current:
            continue
        name = ep['media_title']
        suffix = 2
        while ep['media_title'] in used:
            ep['media_title'] = f'{name} ({suffix})'
            suffix += 1
        used.add(ep['media_title'])
    return queue, current


def playlist_add_mpv(mpv: MPV, data, eps_data=None, limit=10):
    if not mpv:
        logger.error('mpv not found skip playlist_add_mpv')
        return {}
    rows = list_episodes(data, defer_cd2=True) if eps_data is None else eps_data
    episodes, cur_index = _mpv_queue(data, rows or [data])
    _ensure_mpv_chapter_listener(mpv)
    # ``data`` is the parser result used to launch mpv.  Register it first so
    # its exact startup gateway path remains available even if list_episodes
    # obtains a different short-lived URL for the same item.
    _register_mpv_chapter_data(
        mpv, data, getattr(mpv, '_etlp_startup_media_path', None), data.get('media_path'))
    # 检查是否是新版loadfile命令
    # https://github.com/mpv-player/mpv/commit/c678033
    new_loadfile_cmd = False
    try:
        for c in mpv.command('get_property', 'command-list'):
            if c['name'] == 'loadfile':
                for a in c['args']:
                    if a['name'] == 'index':
                        new_loadfile_cmd = True
    except Exception:
        pass

    def loop_episodes(eps, insert=False):
        for ep in eps:
            media_title = ep['media_title']
            if ep['is_start_file']:
                _register_mpv_chapter_data(
                    mpv, ep, getattr(mpv, '_etlp_startup_media_path', None), data.get('media_path'))
                _inject_mpv_chapters(mpv)
                continue

            sub_cmd = ''
            main_ep_sub = data.get('sub_file', '')
            if sub_file := ep['sub_file']:
                sub_file = prepare_subtitle(sub_file, ep)
                ep['sub_file'] = sub_file
                # mpvnet 不支持 sub-files-toggle
                if main_ep_sub and not getattr(mpv, 'is_mpvnet'):
                    sub_cmd = f',sub-files-remove={main_ep_sub},sub-files-append={main_ep_sub}'
                    sub_cmd = sub_cmd + f',sub-files-append={sub_file}'
                else:
                    sub_cmd = f',sub-file={sub_file}'

            options = (f'force-media-title="{media_title}"'
                       f',osd-playing-msg="{media_title}",start=0{sub_cmd}')
            if sub_inner_idx := ep.get('sub_inner_idx'):
                options += f',sid={sub_inner_idx}'
            if insert:
                mpv_cmd = ['loadfile', ep['media_path'], 'insert-at', '0', options]
            else:
                mpv_cmd = ['loadfile', ep['media_path'], 'append', '-1', options]
            logger.debug('mpv playlist entry prepared')
            if not new_loadfile_cmd:
                del mpv_cmd[-2]
                if insert:
                    logger.info('playlist insert disabled, require mpv version >= 0.38')
                    break
            _register_mpv_chapter_data(mpv, ep, mpv_cmd[1])
            try:
                mpv.command(*mpv_cmd)
            except (OSError, MPVError):
                # MPVError is not an OSError; both it and a closed IPC socket
                # are expected during player shutdown and must be harmless.
                logger.error('mpv exit: playlist IPC unavailable')
                return {}
            ep['mpv_cmd'] = mpv_cmd

    playlist_data = {ep['media_title']: ep for ep in episodes}
    pre_list = episodes[max(0, cur_index - limit):cur_index] if new_loadfile_cmd else []
    suf_list = episodes[cur_index:cur_index + max(1, limit)]
    # The full season remains selectable, but only this mpv window needs
    # gateway entries. Reuse the exact address already opened for startup.
    startup_path = getattr(mpv, '_etlp_startup_media_path', None) or data.get('media_path')
    ordered = pre_list + suf_list
    for ep in ordered:
        if ep['is_start_file'] and startup_path and '_cd2_fallback_url' in ep:
            ep['media_path'] = startup_path
            ep['use_strm_cd2_url'] = bool(data.get('use_strm_cd2_url') and data.get('media_path') == startup_path)
            del ep['_cd2_fallback_url']
        else:
            prepare_cd2_episode(ep)
    has_playlist_entries = len(ordered) > 1
    # Until the inserts have finished mpv position 0 is the startup file,
    # not necessarily the first entry of the final queue.
    mpv.mpv_playlist_titles = [data['media_title']]
    mpv._etlp_positions_ready = not has_playlist_entries

    def adding_thread():
        try:
            if configs.raw.getboolean('dev', 'mpv_ipc_playlist_data', fallback=False):
                safe_playlist_data = redact_playlist_data_for_ipc(playlist_data)
                mpv.command('script-message', 'etlp-playlist-data',
                            json.dumps(safe_playlist_data, ensure_ascii=False))
            if has_playlist_entries and not _wait_for_mpv_playback_start(mpv):
                logger.info('mpv playlist add skipped: playback did not start')
                return
            suf_thread = threading.Thread(target=loop_episodes, args=(suf_list,))
            pre_thread = threading.Thread(target=loop_episodes, args=(reversed(pre_list), True))
            suf_thread.start()
            pre_thread.start()
            suf_thread.join()
            pre_thread.join()
            if all(ep['is_start_file'] or ep.get('mpv_cmd') for ep in ordered):
                mpv.mpv_playlist_titles = [ep['media_title'] for ep in ordered]
                mpv._etlp_positions_ready = True
            mpv.command('script-message', 'etlp-playlist-done')
        except (OSError, MPVError):
            logger.info('mpv playlist add stopped: IPC unavailable')

    threading.Thread(target=adding_thread, daemon=True).start()
    return playlist_data


def _progress_position(mpv, index, media_title):
    """Validate a fallback against the original ETLP order after a manual queue edit."""
    titles = getattr(mpv, 'mpv_playlist_titles', None)
    if not titles or not 0 <= index < len(titles):
        return None
    if media_title == titles[index]:
        return index
    try:
        live = mpv.command('get_property', f'playlist/{index}/title')
    except (OSError, MPVError):
        live = None
    if not live or live == titles[index]:
        # Older players may not expose the entry title.
        return index
    if not media_title and titles.count(live) == 1:
        return titles.index(live)
    return None


def stop_sec_mpv(mpv: MPV, stop_sec_only=True, positions=None, **_):
    if not mpv:
        logger.error('mpv not found, skip stop_sec_mpv')
        return None if stop_sec_only else {}
    stop_sec = None
    name_stop_sec_dict = positions if positions is not None else {}
    name_total_sec_dict = {}
    mpv.mpv_stop_sec_by_pos = {}

    chapters_dict = {}
    chapter_skipped = []
    intro_settings = configs.ini_str_split('dev', 'skip_intro', fallback='') or [None] * 6
    dura_start, dura_end, jitter_sec, limit_start, limit_end, *intro_titles = intro_settings

    @mpv.on_event('file-loaded')
    def chapters_info_gen(_event_data):
        chapters_dict.clear()
        # 顺便获取判断 strm 是否播放完成所需的 total_sec 数据。
        # 若视频秒加载，会没这个事件，导致首集数据获取失败，不过 strm 一般没这么快加载，先不管。
        if total_sec := mpv.command('get_property', 'duration'):
            _t = mpv.command('get_property', 'media-title')
            name_total_sec_dict[_t] = total_sec
            if '.strm' in _t:
                logger.info(f'mpv: get strm file {total_sec=}')

    while True:
        try:
            playlist_epoch = getattr(mpv, '_etlp_playlist_epoch', None)
            positions_ready = getattr(mpv, '_etlp_positions_ready', True)
            media_title = mpv.command('get_property', 'media-title')
            tmp_sec = mpv.command('get_property', 'time-pos')
            speed = mpv.command('get_property', 'speed')
            mpv_pos = mpv.command('get_property', 'playlist-current-pos')

            chapters_raw = mpv.command('get_property', 'chapter-list') if dura_start else None
            chapter_index = mpv.command('get_property', 'chapter') if dura_start else None
            chapter_unique = f'{media_title}-{chapter_index}' if dura_start else None
            if not tmp_sec:
                print('.', end='')
            else:
                mpv_play_speed[media_title] = speed
                stop_sec = tmp_sec
                if not stop_sec_only:
                    if media_title:
                        name_stop_sec_dict[media_title] = tmp_sec
                    try:
                        index = _progress_position(mpv, int(mpv_pos), media_title) if positions_ready else None
                        if (index is not None and getattr(mpv, '_etlp_positions_ready', True)
                                and playlist_epoch is getattr(mpv, '_etlp_playlist_epoch', None)):
                            mpv.mpv_stop_sec_by_pos[index] = tmp_sec
                    except (TypeError, ValueError):
                        pass

                if not chapters_dict and dura_start and chapters_raw:
                    dura_start, dura_end, jitter_sec = int(dura_start), int(dura_end), int(jitter_sec)
                    limit_start, limit_end = int(limit_start) / 100, int(limit_end) / 100
                    intro_titles = [_.lower() for _ in intro_titles if _]
                    hint_only = 'hint_only' in intro_titles
                    duration = mpv.command('get_property', 'duration') or 36000
                    for i, c in enumerate(chapters_raw):
                        key = f'{media_title}-{i}'
                        if i == len(chapters_raw) - 1:
                            c['end'] = duration
                        else:
                            n_c = chapters_raw[i + 1]
                            c['end'] = n_c['time']
                        c_start_pos, c_end_pos = c['time'], c['end']
                        if (limit_start < c_end_pos < 0.5) or (0.5 < c_start_pos and c_end_pos < limit_end):
                            continue
                        dura_sec = dura_start if c_start_pos < 0.5 else dura_end
                        c['hint_only'] = hint_only
                        if abs(c['end'] - c['time'] - dura_sec) < jitter_sec:
                            chapters_dict[key] = c
                        if c['title'].lower() in intro_titles:
                            chapters_dict[key] = c
                    if int(duration) > 3600:
                        chapters_dict = {'_is_movie': False}
                if chapter_unique in chapters_dict and chapter_unique not in chapter_skipped:
                    msg_style = r'${osd-ass-cc/0}{\an3}${osd-ass-cc/1}'
                    title_log = f'chapter={chapters_dict[chapter_unique]["title"]}, {media_title=}'
                    if chapters_dict[chapter_unique].get('hint_only'):
                        mpv.command('expand-properties', 'show-text', msg_style + 'Intro Chapter Found', 1500)
                        logger.info(f'intro found, show hint message, {title_log}')
                    else:
                        mpv.command('expand-properties', 'show-text', msg_style +
                                    'Skip Intro: Jumped to next chapter', 1500)
                        mpv.command('add', 'chapter', 1)
                        logger.info(f'intro found, go to next chapter, {title_log}')
                    chapter_skipped.append(chapter_unique)
            time.sleep(0.5)
        except Exception:
            stop_sec = stop_sec and int(stop_sec)
            logger.info(f'mpv exit, return stop sec, {stop_sec=}')
            return stop_sec if stop_sec_only else (name_stop_sec_dict, name_total_sec_dict)
