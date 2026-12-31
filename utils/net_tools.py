import hashlib
import json
import os.path
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from utils.configs import configs, MyLogger
from utils.http_security import (ETLP_PROTOCOL_HEADER, ETLP_PROTOCOL_VERSION,
                                 bearer_header, is_local_http_server_url)

ssl_context = ssl.SSLContext() if configs.raw.getboolean('dev', 'skip_certificate_verify', fallback=False) else None

logger = MyLogger()
ETLP_USER_AGENT = 'embyToLocalPlayer/1.1'
_REDIRECT_CACHE_LIMIT = 256
_redirect_cache_lock = threading.Lock()
redirect_url_cache = {}
subtitle_cache_cleaned = False


def safe_url(url):
    parts = urllib.parse.urlsplit(url)
    quoted_path = urllib.parse.quote(parts.path, safe="/%")
    return urllib.parse.urlunsplit((
        parts.scheme,
        parts.netloc,
        quoted_path,
        parts.query,
        parts.fragment,
    ))


def requests_urllib(host, params=None, _json=None, decode=False, timeout=5.0, headers=None, req_only=False,
                    http_proxy='', get_json=False, save_path='', retry=5, silence=False, res_only=False,
                    method=None):
    _json = json.dumps(_json).encode('utf-8') if _json is not None else None
    params = urllib.parse.urlencode(params) if params else None
    host = host + '?' + params if params else host
    host = safe_url(host)
    log_host = urllib.parse.urlsplit(host)._replace(query='', fragment='').geturl()
    req = urllib.request.Request(host, method=method)
    http_proxy = http_proxy or configs.script_proxy
    if http_proxy and not host.startswith(('http://127.0.0.1', 'http://localhost')):
        req.set_proxy(http_proxy, 'http')
        if host.startswith('https'):
            req.set_proxy(http_proxy, 'https')
    req.add_header('User-Agent', ETLP_USER_AGENT)
    headers and [req.add_header(k, v) for k, v in headers.items()]
    has_protocol_header = any(k.lower() == ETLP_PROTOCOL_HEADER.lower() for k in (headers or {}))
    if is_local_http_server_url(host) and not has_protocol_header:
        req.add_header(ETLP_PROTOCOL_HEADER, ETLP_PROTOCOL_VERSION)
    if _json or get_json:
        req.add_header('Content-Type', 'application/json; charset=utf-8')
        req.add_header('Accept', 'application/json')
    if req_only:
        return req

    response = None
    for try_times in range(1, retry + 1):
        try:
            response = urllib.request.urlopen(req, _json, timeout=timeout, context=ssl_context)
            if res_only:
                return response
            break
        except socket.timeout:
            logger.error(f'urllib timeout {try_times=} host={log_host}', silence=silence)
            if try_times == retry:
                raise TimeoutError(f'{try_times=} host={log_host}') from None
        except urllib.error.HTTPError as e:
            if e.code == 304 and res_only:
                return e
            logger.error(f'urllib {try_times=} host={log_host}\n{str(e)[:100]}', silence=silence)
            if try_times == retry:
                try:
                    e.close()
                except Exception:
                    pass
                raise ConnectionError(f'{try_times=} host={log_host} \n{str(e)[:100]}') from None
            try:
                e.close()
            except Exception:
                pass
        except urllib.error.URLError as e:
            logger.error(f'urllib {try_times=} host={log_host}\n{str(e)[:100]}', silence=silence)
            if try_times == retry:
                raise ConnectionError(f'{try_times=} host={log_host} \n{str(e)[:100]}') from None
    if decode:
        return response.read().decode()
    if get_json:
        return json.loads(response.read().decode())
    if save_path:
        folder = os.path.dirname(save_path)
        if not os.path.exists(folder):
            os.mkdir(folder)
        with open(save_path, 'wb') as f:
            f.write(response.read())
        return save_path


class SkipHTTPRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, hdrs, newurl):
        return


class FollowHTTPRedirectHandler(urllib.request.HTTPRedirectHandler):
    def http_error_301(self, req, fp, code, msg, hdrs):
        # 避免重复301，原因未知
        return


def check_miss_runtime_start_sec(netloc, item_id, basename, start_sec=0, stop_sec=None):
    href = configs.raw.get('dev', 'server_side_href', fallback='').strip().strip('/')
    href = href or 'http://127.0.0.1:58000'
    url = f'{href}/miss_runtime_start_sec'
    params = {'netloc': netloc, 'item_id': item_id, 'basename': basename}
    get_json = True
    if stop_sec is not None:
        params['stop_sec'] = stop_sec
        get_json = False
    headers = {}
    if not is_local_http_server_url(href):
        token = configs.raw.get('dev', 'http_server_token', fallback='').strip()
        if token:
            headers['Authorization'] = bearer_header(token)
    try:
        res = requests_urllib(url, params=params, headers=headers, get_json=get_json, timeout=3, retry=3)
        if res and start_sec == 0:
            return res['start_sec']
    except Exception:
        logger.info('check_miss_runtime: can not connect to server, check server_side_href setting')


def _redirect_cache_key(source, key_trim, follow_redirect):
    if key_trim:
        # Filter by parameter name without re-encoding signed fields or losing
        # duplicate values, flags or parameters following the session ID.
        query = '&'.join(field for field in source.query.split('&')
                         if urllib.parse.unquote_plus(field.partition('=')[0]) != key_trim)
        source = source._replace(query=query)
    return bool(follow_redirect), hashlib.sha256(source.geturl().encode('utf-8')).digest()


def _redirect_rules():
    raw = configs.raw.get('dev', 'redirect_expire_minute', raw=True, fallback='')
    rules = {}
    for entry in raw.replace('；', ';').replace('：', ':').split(';'):
        keyword, _, minutes = entry.rpartition(':')
        try:
            seconds = float(int(minutes) * 60)
        except (ValueError, OverflowError):
            continue
        if keyword.strip() and seconds >= 0:
            rules[keyword.strip()] = seconds
    return rules


def _redirect_lifetime(source):
    host = source.netloc.rsplit('@', 1)[-1].casefold()
    origin = f'{source.scheme}://{host}'
    earliest, lifetime = float('inf'), float('inf')
    for keyword, seconds in _redirect_rules().items():
        if '/' in keyword:
            # Explicit URL or path rules keep the path's original case.
            scheme, separator, rest = keyword.rpartition('://')
            authority, slash, path = rest.partition('/')
            prefix = (scheme + separator + authority).casefold()
            if prefix and origin.endswith(prefix) and source.path.startswith(slash + path):
                index = len(origin) - len(prefix)
            else:
                index = source.path.find(keyword)
                if index >= 0:
                    index += len(origin)
        else:
            index = host.find(keyword.casefold())
            if index >= 0:
                index += len(origin) - len(host)
        if 0 <= index < earliest:
            earliest, lifetime = index, seconds
    return lifetime


def _expire_redirects_locked(now):
    for key, (_, deadline) in tuple(redirect_url_cache.items()):
        if deadline <= now:
            del redirect_url_cache[key]


def _cached_redirect(key, *, publish=None):
    """Read or fill one slot. A concurrent lookup may already have filled it."""
    with _redirect_cache_lock:
        now = time.monotonic()
        cached = redirect_url_cache.get(key)
        if cached:
            if now < cached[1]:
                return cached[0]
            del redirect_url_cache[key]
        if publish is None or now >= publish[1]:
            return None
        if len(redirect_url_cache) >= _REDIRECT_CACHE_LIMIT:
            _expire_redirects_locked(now)
            if len(redirect_url_cache) >= _REDIRECT_CACHE_LIMIT:
                del redirect_url_cache[next(iter(redirect_url_cache))]
        redirect_url_cache[key] = publish
        return publish[0]


def check_redirect_cache_expired_loop():
    if not any(_redirect_rules().values()):
        return
    while True:
        with _redirect_cache_lock:
            _expire_redirects_locked(time.monotonic())
        time.sleep(300)


def get_redirect_url(url, key_trim='PlaySessionId', follow_redirect=False):
    jump_url = url
    start = time.monotonic()
    try:
        source = urllib.parse.urlsplit(url)
        key = _redirect_cache_key(source, key_trim, follow_redirect)
        if cached := _cached_redirect(key):
            return cached

        redirect_handler = FollowHTTPRedirectHandler if follow_redirect else SkipHTTPRedirectHandler
        # FollowHTTPRedirectHandler, # 系统代理有可能很慢，默认不启用
        timeout = 30 if follow_redirect else 5
        handlers = [
            urllib.request.HTTPSHandler(context=ssl_context),
            redirect_handler,
        ]
        opener = urllib.request.build_opener(*handlers)
        request = requests_urllib(url, req_only=True)
        try:
            with opener.open(request, timeout=timeout) as response:
                jump_url = response.url
        except urllib.error.HTTPError as e:
            try:
                if e.code in (301, 302) and e.headers.get('Location'):
                    jump_url = urllib.parse.urljoin(e.url, e.headers['Location'])
                else:
                    logger.error(f'get_redirect_url: HTTP {e.code}')
            finally:
                e.close()
        # A request path may have been quoted without an actual redirect.
        target = urllib.parse.urlsplit(jump_url)
        if (target.scheme not in ('http', 'https') or not target.netloc
                or safe_url(jump_url) == request.full_url):
            jump_url = url
    except Exception as e:
        logger.error(f'get_redirect_url failed error_type={type(e).__name__}')
        jump_url = url
    finished = time.monotonic()
    _log = f'get_redirect_url: used time={str(finished - start)[:4]}'
    if jump_url != url:
        logger.info(f'{_log} success')
        lifetime = _redirect_lifetime(source)
        if lifetime:
            _cached_redirect(key, publish=(jump_url, finished + lifetime))
    else:
        logger.info(f'{_log} fail\nredirect not found, may need to disable it')
    return jump_url


def change_emby_play_position(scheme, netloc, item_id, api_key, stop_sec, play_session_id, device_id, **kwargs):
    if stop_sec > 10 * 60 * 60:
        logger.error('stop_sec error, check it')
        return
    ticks = stop_sec * 10 ** 7
    params = {
        'X-Emby-Token': api_key,
        'X-Emby-Device-Id': device_id,
        'X-Emby-Client': 'embyToLocalPlayer',
        'X-Emby-Device-Name': 'embyToLocalPlayer',
    }
    # 若省略该请求，低版本 Emby/4.8.0.64 继续观看无法新增条目，高版本 Emby 直接回传失败。
    requests_urllib(f'{scheme}://{netloc}/emby/Sessions/Playing',
                    params=params,
                    _json={
                        'ItemId': item_id,
                        'PlaySessionId': play_session_id,
                    })
    requests_urllib(f'{scheme}://{netloc}/emby/Sessions/Playing/Stopped',
                    params=params,
                    _json={
                        'PositionTicks': ticks,
                        'ItemId': item_id,
                        'PlaySessionId': play_session_id,
                    })


def realtime_playing_request_sender(data, cur_sec, method='playing', is_paused=None) -> bool:
    if data.get('server') != 'emby':
        return False
    ticks = int(cur_sec * 10 ** 7)
    url_path = {
        'start': 'Sessions/Playing',
        'playing': 'Sessions/Playing/Progress',
        'end': 'Sessions/Playing/Stopped',
    }[method]
    params = {
        'X-Emby-Token': data['api_key'],
        'X-Emby-Device-Id': data['device_id'],
        'X-Emby-Device-Name': 'embyToLocalPlayer',
    }
    _json = {
        # Emby uses these event names case-sensitively.  Keep the existing
        # feedback path compatible while matching the server's protocol.
        'EventName': 'TimeUpdate',
        'ItemId': data['item_id'],
        'MediaSourceId': data['media_source_id'],
        'PlayMethod': 'DirectStream',
        'PlaySessionId': data['play_session_id'],
        'PositionTicks': ticks,
        'RepeatMode': 'RepeatNone',
    }
    if is_paused is not None:
        _json['IsPaused'] = is_paused
    for attempt in range(2):
        try:
            requests_urllib(f'{data["scheme"]}://{data["netloc"]}/emby/{url_path}',
                            params=params,
                            _json=_json,
                            headers=data['headers'],
                            timeout=10,
                            retry=1)
            return True
        except Exception:
            if attempt == 0:
                time.sleep(1)
    return False


def update_server_playback_progress(stop_sec, data):
    if not configs.raw.getboolean('emby', 'update_progress', fallback=True):
        return
    if stop_sec is None:
        logger.error('stop_sec is None skip update progress')
        return
    file_path = data['file_path']
    ext = os.path.splitext(file_path)[-1].lower()
    # iso 回传会被标记已观看。
    normal_file = False if ext.endswith(('.iso', '.m3u8')) else True
    server = data['server']
    stop_sec = int(stop_sec)
    stop_sec = stop_sec - 2 if stop_sec > 5 else stop_sec

    if not normal_file:
        logger.info(f'skip update progress because media is {ext}')
        return
    if server != 'emby':
        return
    change_emby_play_position(stop_sec=stop_sec, **data)
    logger.info(f'update progress: {data["basename"]} {stop_sec=}')


def _subtitle_cache_hash(file_path):
    digest = hashlib.sha256()
    with open(file_path, 'rb') as file:
        while chunk := file.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _subtitle_cache_metadata_path(cache_path):
    return f'{cache_path}.meta.json'


def _load_subtitle_cache_metadata(metadata_path, cache_path, cache_key):
    try:
        with open(metadata_path, encoding='utf-8') as file:
            metadata = json.load(file)
        if not isinstance(metadata, dict):
            return None
        content_hash = metadata.get('sha256')
        file_size = metadata.get('size')
        if (metadata.get('version') != 1 or metadata.get('source') != cache_key
                or not re.fullmatch(r'[0-9a-f]{64}', content_hash or '')
                or not isinstance(file_size, int) or isinstance(file_size, bool)
                or file_size <= 0 or file_size != os.path.getsize(cache_path)):
            return None
        if _subtitle_cache_hash(cache_path) != content_hash:
            return None
        return metadata
    except (OSError, TypeError, ValueError):
        return None


def _subtitle_response_status(response):
    status = getattr(response, 'status', None)
    if status is None:
        status = getattr(response, 'code', None)
    if status is None and hasattr(response, 'getcode'):
        status = response.getcode()
    return status or 200


def _subtitle_response_header(response, name):
    headers = getattr(response, 'headers', None)
    value = headers.get(name) if headers is not None else None
    if value is None and hasattr(response, 'getheader'):
        value = response.getheader(name)
    return value.strip() if isinstance(value, str) and value.strip() else None


def _download_subtitle_cache(url, temp_path, headers=None):
    response = requests_urllib(url, headers=headers, res_only=True, retry=3)
    try:
        status = _subtitle_response_status(response)
        if status == 304:
            return None
        if not 200 <= status < 300:
            raise ConnectionError(f'subtitle response status={status}')
        with open(temp_path, 'wb') as file:
            while chunk := response.read(1024 * 1024):
                file.write(chunk)
        return {
            'etag': _subtitle_response_header(response, 'ETag'),
            'last_modified': _subtitle_response_header(response, 'Last-Modified'),
        }
    finally:
        response.close()


def _write_subtitle_cache_metadata(metadata_path, metadata):
    temp_path = f'{metadata_path}.{threading.get_ident()}.part'
    try:
        with open(temp_path, 'w', encoding='utf-8', newline='\n') as file:
            json.dump(metadata, file, ensure_ascii=False, sort_keys=True)
            file.write('\n')
        os.replace(temp_path, metadata_path)
    finally:
        try:
            if os.path.exists(temp_path):
                os.remove(temp_path)
        except OSError:
            pass


def cache_sub_file(url):
    """Cache an Emby subtitle URL while revalidating reused cache paths."""
    global subtitle_cache_cleaned
    cache_dir = os.path.join(configs.cwd, '.tmp', 'subtitles')
    os.makedirs(cache_dir, exist_ok=True)

    if not subtitle_cache_cleaned:
        subtitle_cache_cleaned = True
        max_age_days = max(
            0, configs.raw.getint('dev', 'strm_local_subtitle_cache_days', fallback=30))
        max_size_mb = max(
            0, configs.raw.getint('dev', 'strm_local_subtitle_cache_max_mb', fallback=200))
        cache_files = []
        now = time.time()
        for entry in os.scandir(cache_dir):
            if not entry.is_file():
                continue
            try:
                stat = entry.stat()
                if entry.name.endswith('.part') or (
                        max_age_days and now - stat.st_mtime > max_age_days * 86400):
                    os.remove(entry.path)
                    continue
                cache_files.append((stat.st_mtime, stat.st_size, entry.path))
            except OSError:
                continue
        if max_size_mb:
            total_size = sum(item[1] for item in cache_files)
            for _, file_size, file_path in sorted(cache_files):
                if total_size <= max_size_mb * 1024 * 1024:
                    break
                try:
                    os.remove(file_path)
                    total_size -= file_size
                except OSError:
                    pass

    url_parts = urllib.parse.urlsplit(url)
    sub_ext = os.path.splitext(urllib.parse.unquote(url_parts.path))[1].lower()
    if not re.fullmatch(r'\.[a-z0-9]{1,10}', sub_ext):
        sub_ext = '.srt'
    cache_key_url = urllib.parse.urlunsplit((
        url_parts.scheme, url_parts.netloc, url_parts.path, '', ''))
    cache_key = hashlib.sha256(cache_key_url.encode('utf-8')).hexdigest()[:24]
    cache_path = os.path.join(cache_dir, f'{cache_key}{sub_ext}')
    metadata_path = _subtitle_cache_metadata_path(cache_path)
    cache_exists = os.path.isfile(cache_path) and os.path.getsize(cache_path) > 0
    metadata = _load_subtitle_cache_metadata(metadata_path, cache_path, cache_key) if cache_exists else None
    request_headers = {}
    if metadata:
        if metadata.get('etag'):
            request_headers['If-None-Match'] = metadata['etag']
        if metadata.get('last_modified'):
            request_headers['If-Modified-Since'] = metadata['last_modified']

    temp_path = f'{cache_path}.{threading.get_ident()}.part'
    try:
        response_metadata = _download_subtitle_cache(url, temp_path, headers=request_headers or None)
        if response_metadata is None:
            logger.info(f'strm local subtitle cache revalidated: {os.path.basename(cache_path)}')
            return cache_path
        if not os.path.isfile(temp_path) or os.path.getsize(temp_path) == 0:
            raise OSError('downloaded subtitle is empty')
        content_hash = _subtitle_cache_hash(temp_path)
        old_hash = metadata.get('sha256') if metadata else (
            _subtitle_cache_hash(cache_path) if cache_exists else None)
        if not cache_exists or content_hash != old_hash:
            os.replace(temp_path, cache_path)
        else:
            os.remove(temp_path)
        new_metadata = {
            'version': 1,
            'source': cache_key,
            'sha256': content_hash,
            'size': os.path.getsize(cache_path),
        }
        for key in ('etag', 'last_modified'):
            if response_metadata.get(key):
                new_metadata[key] = response_metadata[key]
        _write_subtitle_cache_metadata(metadata_path, new_metadata)
        action = 'refreshed' if cache_exists else 'cached'
        logger.info(f'strm local subtitle {action}: {os.path.basename(cache_path)}')
        return cache_path
    except Exception as exc:
        try:
            if os.path.exists(temp_path):
                os.remove(temp_path)
        except OSError:
            pass
        logger.error(f'strm local subtitle cache failed, fallback to HTTP: {exc}')
        return url
