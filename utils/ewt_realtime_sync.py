"""Watch Together v1 real-time WebSocket sync adapter for ETLP + mpv.

Implements the complete v1 protocol (Phase 3A + Phase 3B) defined in
``EmbyWatchTogether/docs/realtime-sync-protocol.md``:
- Client -> Server frames strictly encode ``Data`` as a JSON string.
- Dual-peer Play / Pause / Seek with echo suppression and Ack confirmation.
- Buffering wait (``paused-for-cache`` -> ``WatchTogetherSyncBuffer``).
- Proportional playback speed drift convergence (200ms..2000ms -> 0.94x..1.06x,
  >2000ms -> precise Seek with cooldown, always restored to 1.0x on pause,
  buffering, fallback, disconnect or stop).
- Primary-initiated remote ``WatchTogetherSyncSwitchItem`` handling.
"""

import json
import threading
import time
import uuid

from utils.configs import MyLogger
from utils.players import mpv_seek, mpv_set_pause, mpv_set_speed


logger = MyLogger()

PROTOCOL_VERSION = 1

MSG_HELLO = 'WatchTogetherSyncHello'
MSG_WELCOME = 'WatchTogetherSyncWelcome'
MSG_PING = 'WatchTogetherSyncPing'
MSG_PONG = 'WatchTogetherSyncPong'
MSG_EVENT = 'WatchTogetherSyncEvent'
MSG_BUFFER = 'WatchTogetherSyncBuffer'
MSG_SWITCH_ITEM = 'WatchTogetherSyncSwitchItem'
MSG_STATE = 'WatchTogetherSyncState'
MSG_ACK = 'WatchTogetherSyncAck'
MSG_LEAVE = 'WatchTogetherSyncLeave'
MSG_FALLBACK = 'WatchTogetherSyncFallback'

ALL_SERVER_MESSAGE_TYPES = frozenset({
    MSG_WELCOME.lower(),
    MSG_PONG.lower(),
    MSG_STATE.lower(),
    MSG_SWITCH_ITEM.lower(),
    MSG_ACK.lower(),
    MSG_FALLBACK.lower(),
})

DEFAULT_HEARTBEAT_INTERVAL_SEC = 2.5
DEFAULT_SEEK_THRESHOLD_SEC = 1.5
DEFAULT_REMOTE_SEEK_EPSILON_SEC = 0.35
ACK_POSITION_TOLERANCE_SEC = 1.25
ACK_SEEK_TIMEOUT_SEC = 1.8
ACK_STATE_TIMEOUT_SEC = 0.75
DEFAULT_ECHO_SUPPRESS_SEC = 1.2
MAX_EXTRAPOLATION_MS = 10000.0

DRIFT_DEADZONE_MS = 200.0
DRIFT_HARD_SEEK_MS = 2000.0
DRIFT_SPEED_MIN = 0.94
DRIFT_SPEED_MAX = 1.06
DRIFT_HARD_SEEK_COOLDOWN_SEC = 5.0
LOCAL_ACTION_DRIFT_GUARD_SEC = 2.0


def _field(mapping, name, default=None):
    if not isinstance(mapping, dict):
        return default
    expected = str(name).lower()
    for key, value in mapping.items():
        if str(key).lower() == expected:
            return value
    return default


def is_ewt_realtime_message_type(message_type):
    if not message_type:
        return False
    return str(message_type).strip().lower() in ALL_SERVER_MESSAGE_TYPES


def compute_drift_correction(drift_ms):
    """Return ('none'|'speed'|'seek', target_speed) for signed drift_ms."""

    abs_drift = abs(float(drift_ms))
    if abs_drift <= DRIFT_DEADZONE_MS:
        return 'none', 1.0
    if abs_drift <= DRIFT_HARD_SEEK_MS:
        speed = 1.0 - (float(drift_ms) / 10000.0)
        speed = max(DRIFT_SPEED_MIN, min(DRIFT_SPEED_MAX, round(speed, 3)))
        return 'speed', speed
    return 'seek', 1.0


class EwtRealtimeSyncClient:
    """Self-contained v1 real-time sync state machine for one mpv playback."""

    def __init__(
        self,
        *,
        device_id,
        item_id='',
        media_source_id='',
        play_session_id='',
        session_id='',
        client_tag='etlp-mpv',
        send_ws_message,
        get_snapshot,
        player=None,
        switch_item_handler=None,
        is_current_media=None,
        clock=None,
        utc_ms_clock=None,
        seek_threshold_sec=DEFAULT_SEEK_THRESHOLD_SEC,
        echo_suppress_sec=DEFAULT_ECHO_SUPPRESS_SEC,
        enabled=True,
    ):
        self.enabled = bool(enabled)
        self.device_id = str(device_id or '')
        self.item_id = str(item_id or '')
        self.media_source_id = str(media_source_id or '')
        self.play_session_id = str(play_session_id or '')
        self.session_id = str(session_id or '')
        self.client_tag = str(client_tag or 'etlp-mpv')[:32]
        self._send_ws_message = send_ws_message
        self._get_snapshot = get_snapshot
        self._player = player
        self._switch_item_handler = switch_item_handler
        self._is_current_media = is_current_media
        self._clock = clock or time.monotonic
        self._utc_ms_clock = utc_ms_clock or (lambda: int(time.time() * 1000))
        self._seek_threshold_sec = max(0.5, float(seek_threshold_sec))
        self._echo_suppress_sec = max(0.2, float(echo_suppress_sec))

        self._lock = threading.RLock()
        self._send_lock = threading.RLock()
        self._player_lock = threading.RLock()
        self._generation = None
        self._retired = False
        self._last_pong_seq = 0
        self._last_state_ms = 0
        self._last_hello_at = -1e9
        self._applying_state = False
        self._mode = 'waiting'
        self._room_id = None
        self._is_primary = False
        self._revision = 0
        self._peer_connected = False
        self._heartbeat_interval_sec = DEFAULT_HEARTBEAT_INTERVAL_SEC
        self._last_ping_sent_at = 0.0
        self._ping_seq = 0
        self._rtt_ms = None
        self._clock_offset_ms = 0.0
        self._has_clock_offset = False
        self._suppress_until = 0.0
        self._suppressed_paused = None
        self._suppressed_position_sec = None
        self._last_snapshot_pos = None
        self._last_snapshot_paused = None
        self._last_snapshot_buffering = False
        self._last_snapshot_at = None
        self._last_snapshot_media_title = ''
        self._snapshot_seq = 0
        self._last_sample_seq = 0
        self._has_local_snapshot = False
        self._local_action_guard_until = 0.0
        self._pending_local_event_id = None
        self._last_playback_rate = 1.0
        self._last_drift_seek_at = -1e9
        self._speed_adjusted = False

    @property
    def mode(self):
        with self._lock:
            return self._mode

    @property
    def is_realtime_active(self):
        with self._lock:
            return self._mode == 'realtime'

    @property
    def is_primary(self):
        with self._lock:
            return self._is_primary

    @property
    def revision(self):
        with self._lock:
            return self._revision

    @property
    def rtt_ms(self):
        with self._lock:
            return self._rtt_ms

    @property
    def clock_offset_ms(self):
        with self._lock:
            return self._clock_offset_ms

    def _capabilities(self):
        caps = ['play', 'pause', 'seek', 'buffering', 'speed']
        if callable(self._switch_item_handler):
            caps.append('switch_item')
        return caps

    def _send_v1(self, message_type, payload, *, ws=None, generation=None):
        """Send one v1 frame with Data strictly JSON-encoded as a string."""

        if not self.enabled:
            return False
        frame = {
            'MessageType': message_type,
            'Data': json.dumps(payload, separators=(',', ':')),
        }
        try:
            return bool(self._send_ws_message(frame, ws=ws, generation=generation))
        except TypeError:
            try:
                return bool(self._send_ws_message(frame))
            except Exception:
                return False
        except Exception:
            return False

    def on_ws_connected(self, ws=None, generation=None, snapshot=None):
        """Announce v1 real-time capability on a freshly connected WebSocket."""

        if not self.enabled:
            return False
        if snapshot is None:
            try:
                snapshot = self._get_snapshot()
            except Exception:
                snapshot = None
        now = self._clock()
        pos_ms = int(max(0.0, float((snapshot or {}).get('position_sec') or 0.0)) * 1000)
        is_paused = bool((snapshot or {}).get('is_paused', False))
        rate = float((snapshot or {}).get('playback_rate') or 1.0)
        if rate <= 0:
            rate = 1.0
        with self._lock:
            self._generation = generation
            self._retired = False
            self._room_id = None
            self._last_state_ms = 0
            self._last_hello_at = now
            self._last_pong_seq = self._ping_seq
            self._last_snapshot_pos = pos_ms / 1000.0
            self._last_snapshot_paused = is_paused
            self._last_snapshot_at = now
            self._last_snapshot_buffering = False
            self._last_snapshot_media_title = str((snapshot or {}).get('media_title') or '').strip()
            self._snapshot_seq += 1
            sample_seq = (snapshot or {}).get('_sample_seq') if isinstance(snapshot, dict) else None
            if isinstance(sample_seq, int) and sample_seq > self._last_sample_seq:
                self._last_sample_seq = sample_seq
            self._has_local_snapshot = False
            self._local_action_guard_until = 0.0
            self._pending_local_event_id = None
            self._last_drift_seek_at = -1e9
            self._suppress_until = 0
            self._mode = 'waiting'
            self._revision = 0
            self._peer_connected = False
            self._last_ping_sent_at = now
            self._last_playback_rate = rate
            payload = {
                'protocolVersion': PROTOCOL_VERSION,
                'deviceId': self.device_id,
                'sessionId': self.session_id,
                'clientTag': self.client_tag,
                'itemId': self.item_id,
                'mediaSourceId': self.media_source_id,
                'playSessionId': self.play_session_id,
                'positionMs': pos_ms,
                'isPaused': is_paused,
                'playbackRate': rate,
                'capabilities': self._capabilities(),
                'clientSentUtcMs': self._utc_ms_clock(),
            }
        sent = self._send_v1(MSG_HELLO, payload, ws=ws, generation=generation)
        if sent:
            logger.info('ewt-realtime hello sent')
        return sent

    def on_ws_tick(self, ws=None, generation=None, now=None):
        """Send periodic v1 Ping heartbeats to keep lease alive and track RTT."""

        if not self.enabled:
            return False
        now = self._clock() if now is None else float(now)
        with self._lock:
            if generation is not None and self._generation is not None and generation != self._generation:
                return False
            if self._retired or now - self._last_ping_sent_at < self._heartbeat_interval_sec:
                return False
            self._last_ping_sent_at = now
            self._ping_seq += 1
            seq = self._ping_seq
            item_id = self.item_id
            pos_ms = (
                int(max(0.0, self._last_snapshot_pos) * 1000)
                if self._last_snapshot_pos is not None else None
            )
            paused = self._last_snapshot_paused
            rate = self._last_playback_rate

        payload = {
            'protocolVersion': PROTOCOL_VERSION,
            'seq': seq,
            'clientSentUtcMs': self._utc_ms_clock(),
            'itemId': item_id,
            'playbackRate': rate,
        }
        if pos_ms is not None:
            payload['positionMs'] = pos_ms
        if paused is not None:
            payload['isPaused'] = bool(paused)
        return self._send_v1(MSG_PING, payload, ws=ws, generation=generation)

    def on_item_changed(self, item_id, media_source_id='', snapshot=None, ws=None, generation=None):
        """Notify server (SwitchItem if primary) and re-Hello on a new ItemId."""

        new_item_id = str(item_id or '')
        new_source_id = str(media_source_id or '')
        should_switch_notify = False
        reset_needed = False
        with self._lock:
            was_realtime = self._mode == 'realtime'
            should_switch_notify = bool(was_realtime and self._is_primary and new_item_id)
            self.item_id = new_item_id
            self.media_source_id = new_source_id
            self._last_pong_seq = self._ping_seq
            if was_realtime:
                reset_needed = self._enter_fallback_locked('local_item_changed', reset_rate=True)

        if reset_needed:
            self._reset_player_speed()

        if should_switch_notify:
            pos_ms = int(max(0.0, float((snapshot or {}).get('position_sec') or 0.0)) * 1000)
            is_paused = bool((snapshot or {}).get('is_paused', False))
            with self._lock:
                self._mode = 'waiting'
                self._revision = 0
                self._last_snapshot_pos = pos_ms / 1000.0
                self._last_snapshot_paused = is_paused
                self._last_snapshot_at = self._clock()
                self._last_snapshot_buffering = False
                self._last_snapshot_media_title = str((snapshot or {}).get('media_title') or '').strip()
                self._snapshot_seq += 1
                sample_seq = (snapshot or {}).get('_sample_seq') if isinstance(snapshot, dict) else None
                if isinstance(sample_seq, int) and sample_seq > self._last_sample_seq:
                    self._last_sample_seq = sample_seq
                self._local_action_guard_until = 0.0
                self._pending_local_event_id = None
            return self._send_v1(
                MSG_SWITCH_ITEM,
                {
                    'protocolVersion': PROTOCOL_VERSION,
                    'eventId': f'etlp-sw-{uuid.uuid4().hex[:10]}',
                    'itemId': new_item_id,
                    'mediaSourceId': new_source_id,
                    'startPositionMs': pos_ms,
                    'isPaused': is_paused,
                    'clientSentUtcMs': self._utc_ms_clock(),
                },
                ws=ws,
                generation=generation,
            )

        return self.on_ws_connected(ws=ws, generation=generation, snapshot=snapshot)

    def on_ws_disconnected(self, generation=None):
        """Immediately cancel in-flight real-time state and restore 1.0x speed."""

        reset_needed = False
        with self._lock:
            if generation is not None and self._generation is not None and generation != self._generation:
                return False
            self._retired = True
            reset_needed = self._enter_fallback_locked('ws_disconnected', reset_rate=True)
        if reset_needed:
            self._reset_player_speed()
        return reset_needed

    def on_stop(self, reason='playback_stopped', ws=None, generation=None):
        """Notify server of explicit Leave and restore normal playback rate."""

        reset_needed = False
        was_connected = False
        with self._lock:
            was_connected = not self._retired and (self._generation is not None or self._mode == 'realtime')
            self._retired = True
            reset_needed = self._enter_fallback_locked(reason, reset_rate=True)
        if was_connected and self.enabled:
            self._send_v1(
                MSG_LEAVE,
                {
                    'protocolVersion': PROTOCOL_VERSION,
                    'reason': str(reason or 'playback_stopped')[:48],
                    'clientSentUtcMs': self._utc_ms_clock(),
                },
                ws=ws,
                generation=generation,
            )
        if reset_needed:
            self._reset_player_speed()
        return True

    def _apply_local_snapshot_locked(self, snapshot, now, *, expected_seq=None):
        """Commit one local snapshot atomically under ``self._lock``.

        Returns ``(reset_speed, buffer_payload, event_payload)`` or ``None``
        when the snapshot is stale, applying remote state, or belongs to a
        different / transitioning media item.
        """

        if self._applying_state:
            return None
        if expected_seq is not None and self._snapshot_seq != expected_seq:
            return None
        sample_seq = snapshot.get('_sample_seq')
        if isinstance(sample_seq, int) and sample_seq <= self._last_sample_seq:
            return None
        if self._has_local_snapshot and self._last_snapshot_at is not None and now < self._last_snapshot_at:
            return None
        if not self._is_current_media_snapshot(snapshot):
            return None

        try:
            pos = max(0.0, float(snapshot.get('position_sec')))
        except (TypeError, ValueError):
            return None
        paused = bool(snapshot.get('is_paused', False))
        buffering = bool(snapshot.get('is_buffering', False))
        media_title = str(snapshot.get('media_title') or '').strip()
        try:
            rate = float(snapshot.get('playback_rate') or 1.0)
        except (TypeError, ValueError):
            rate = 1.0
        if rate <= 0:
            rate = 1.0

        prev_pos = self._last_snapshot_pos
        prev_paused = self._last_snapshot_paused
        prev_buffering = self._last_snapshot_buffering
        prev_at = self._last_snapshot_at
        self._last_snapshot_pos = pos
        self._last_snapshot_paused = paused
        self._last_snapshot_buffering = buffering
        self._last_snapshot_at = now
        if media_title:
            self._last_snapshot_media_title = media_title
        self._snapshot_seq += 1
        if isinstance(sample_seq, int) and sample_seq > self._last_sample_seq:
            self._last_sample_seq = sample_seq
        self._has_local_snapshot = True
        self._last_playback_rate = rate

        if self._mode != 'realtime' or prev_pos is None or prev_paused is None:
            return (self._snapshot_seq, False, None, None)

        reset_speed_for_pause_or_buf = bool((paused or buffering) and self._speed_adjusted)
        buffer_payload = None
        if buffering != prev_buffering:
            buffer_payload = {
                'protocolVersion': PROTOCOL_VERSION,
                'state': 'buffering' if buffering else 'ready',
                'itemId': self.item_id,
                'positionMs': int(round(pos * 1000)),
                'clientSentUtcMs': self._utc_ms_clock(),
            }

        # Suppress echoes generated by our own remote state application.
        suppressed = False
        if now < self._suppress_until:
            matches_pause = (
                self._suppressed_paused is None or paused == self._suppressed_paused
            )
            matches_pos = (
                self._suppressed_position_sec is None
                or abs(pos - self._suppressed_position_sec) <= max(self._seek_threshold_sec, 1.5)
            )
            if matches_pause and matches_pos:
                suppressed = True

        event_payload = None
        if not suppressed and not buffering:
            elapsed = max(0.0, now - (prev_at if prev_at is not None else now))
            expected_pos = prev_pos + (0.0 if prev_paused else elapsed * rate)
            pause_changed = paused != prev_paused
            seeked = abs(pos - expected_pos) >= self._seek_threshold_sec

            action = None
            if pause_changed:
                action = 'pause' if paused else 'play'
            elif seeked:
                action = 'seek'

            if action is not None:
                event_id = f'etlp-{uuid.uuid4().hex[:12]}'
                self._suppress_until = 0.0
                self._suppressed_paused = None
                self._suppressed_position_sec = None
                self._local_action_guard_until = now + LOCAL_ACTION_DRIFT_GUARD_SEC
                self._pending_local_event_id = event_id
                event_payload = {
                    'protocolVersion': PROTOCOL_VERSION,
                    'eventId': event_id,
                    'baseRevision': self._revision,
                    'action': action,
                    'itemId': self.item_id,
                    'positionMs': int(round(pos * 1000)),
                    'isPaused': paused,
                    'playbackRate': 1.0 if paused else rate,
                    'clientSentUtcMs': self._utc_ms_clock(),
                }

        return (self._snapshot_seq, reset_speed_for_pause_or_buf, buffer_payload, event_payload)

    def _dispatch_local_snapshot_side_effects(self, result):
        if not result:
            return False
        commit_seq, reset_speed_for_pause_or_buf, buffer_payload, event_payload = result
        if reset_speed_for_pause_or_buf:
            with self._player_lock:
                with self._lock:
                    should_reset = (
                        not self._retired
                        and self._snapshot_seq == commit_seq
                        and self._speed_adjusted
                    )
                if should_reset:
                    self._reset_player_speed()

        sent_any = False
        with self._send_lock:
            if buffer_payload is not None:
                with self._lock:
                    buf_still_valid = (
                        not self._retired
                        and self._mode == 'realtime'
                        and self._last_snapshot_buffering == (buffer_payload['state'] == 'buffering')
                        and (not self.item_id or buffer_payload['itemId'].casefold() == self.item_id.casefold())
                    )
                if buf_still_valid and self._send_v1(MSG_BUFFER, buffer_payload):
                    sent_any = True
                    logger.info(f'ewt-realtime buffer sent state={buffer_payload["state"]}')

            if event_payload is not None:
                with self._lock:
                    event_still_latest = (
                        not self._retired
                        and self._mode == 'realtime'
                        and self._pending_local_event_id == event_payload['eventId']
                        and (not self.item_id or event_payload['itemId'].casefold() == self.item_id.casefold())
                    )
                if event_still_latest:
                    if self._send_v1(MSG_EVENT, event_payload):
                        sent_any = True
                        logger.info(
                            f'ewt-realtime event sent action={event_payload["action"]} '
                            f'pos_ms={event_payload["positionMs"]} paused={str(event_payload["isPaused"]).lower()}'
                        )
                    else:
                        with self._lock:
                            if self._pending_local_event_id == event_payload['eventId']:
                                self._pending_local_event_id = None
                                self._local_action_guard_until = 0.0
        return sent_any

    def on_local_snapshot(self, snapshot, now=None):
        """Observe one mpv snapshot and emit Play/Pause/Seek or Buffer events."""

        if not self.enabled or not isinstance(snapshot, dict):
            return False
        now = self._clock() if now is None else float(now)
        with self._lock:
            result = self._apply_local_snapshot_locked(snapshot, now)
        return self._dispatch_local_snapshot_side_effects(result)

    def handle_message(self, message_type, payload, *, ws=None, generation=None):
        """Handle one server-to-client WatchTogetherSync* message."""

        if (not self.enabled or not message_type or not isinstance(payload, dict)
                or _field(payload, 'ProtocolVersion', PROTOCOL_VERSION) != PROTOCOL_VERSION):
            return False
        normalized = str(message_type).strip().lower()
        with self._lock:
            if self._retired or (generation is not None and self._generation != generation):
                return False
            room = _field(payload, 'RoomId')
            if room and self._room_id and room != self._room_id and normalized != MSG_WELCOME.lower():
                return False
            stamp = _field(payload, 'ServerUtcMs', 0) or 0
            if stamp and stamp < self._last_state_ms:
                return False
        if normalized == MSG_WELCOME.lower():
            return self._handle_welcome(payload)
        if normalized == MSG_PONG.lower():
            return self._handle_pong(payload, ws=ws, generation=generation)
        if normalized == MSG_STATE.lower():
            # The HTTP reporter runs independently. Intermediate player properties
            # while a remote operation is settling must not echo as user input.
            with self._lock:
                self._applying_state = True
            try:
                return self._handle_state(payload, ws=ws, generation=generation)
            finally:
                with self._lock:
                    self._applying_state = False
        if normalized == MSG_SWITCH_ITEM.lower():
            return self._handle_switch_item(payload, ws=ws, generation=generation)
        if normalized == MSG_ACK.lower():
            return self._handle_server_ack(payload)
        if normalized == MSG_FALLBACK.lower():
            return self._handle_fallback(payload)
        return False

    def _handle_welcome(self, payload):
        accepted = bool(_field(payload, 'Accepted', False))
        mode = str(_field(payload, 'Mode', 'waiting') or 'waiting').lower()
        room_id = _field(payload, 'RoomId')
        is_primary = bool(_field(payload, 'IsPrimary', False))
        peer_connected = bool(_field(payload, 'PeerConnected', False))
        hb_ms = _field(payload, 'HeartbeatIntervalMs')
        state = _field(payload, 'State')

        with self._lock:
            item = str(_field(state, 'ItemId') or '')
            if item and item.casefold() != self.item_id.casefold():
                return False
            self._last_state_ms = _field(payload, 'ServerUtcMs', 0) or self._last_state_ms
            self._mode = mode if accepted else 'fallback'
            self._room_id = room_id
            self._is_primary = is_primary
            self._peer_connected = peer_connected
            if isinstance(hb_ms, (int, float)) and hb_ms >= 1000:
                self._heartbeat_interval_sec = float(hb_ms) / 1000.0
            if isinstance(state, dict):
                rev = _field(state, 'Revision')
                if isinstance(rev, (int, float)) and rev > self._revision:
                    self._revision = int(rev)

        logger.info(
            f'ewt-realtime welcome accepted={str(accepted).lower()} '
            f'mode={mode} peer={str(peer_connected).lower()}'
        )
        return True

    def _handle_pong(self, payload, *, ws=None, generation=None):
        recv_utc_ms = self._utc_ms_clock()
        t0 = _field(payload, 'ClientSentUtcMs')
        t1 = _field(payload, 'ServerReceivedUtcMs')
        t2 = _field(payload, 'ServerSentUtcMs')
        mode = str(_field(payload, 'Mode', '') or '').lower()
        peer_connected = bool(_field(payload, 'PeerConnected', False))
        state = _field(payload, 'State')

        seq = int(_field(payload, 'Seq', 0) or 0)
        room = _field(payload, 'RoomId')
        with self._lock:
            if (seq and seq <= self._last_pong_seq) or (t2 and t2 < self._last_state_ms):
                return False
            if isinstance(state, dict):
                item = str(_field(state, 'ItemId') or '')
                state_room = _field(state, 'RoomId')
                if ((item and item.casefold() != self.item_id.casefold())
                        or (state_room and (self._room_id or room) and state_room != (self._room_id or room))
                        or (_field(state, 'Revision', self._revision) or 0) < self._revision):
                    return False
            if seq:
                self._last_pong_seq = seq
            reannounce = bool(_field(payload, 'RequiresHello', False))
            if reannounce and self._clock() - self._last_hello_at < self._heartbeat_interval_sec:
                return False
            if room:
                self._room_id = room
            self._is_primary = bool(_field(payload, 'IsPrimary', self._is_primary))
            restore = mode and mode != 'realtime' and self._speed_adjusted
            if mode and mode != 'realtime':
                self._mode = mode
            self._peer_connected = peer_connected
            if all(isinstance(v, (int, float)) and v > 0 for v in (t0, t1, t2)):
                rtt = max(0.0, float((recv_utc_ms - t0) - (t2 - t1)))
                offset = ((float(t1) - float(t0)) + (float(t2) - float(recv_utc_ms))) / 2.0
                self._rtt_ms = rtt
                if not self._has_clock_offset:
                    self._clock_offset_ms = offset
                    self._has_clock_offset = True
                else:
                    self._clock_offset_ms = 0.7 * self._clock_offset_ms + 0.3 * offset

        if restore:
            self._reset_player_speed()
        if reannounce:
            return self.on_ws_connected(ws=ws, generation=generation)
        if isinstance(state, dict):
            self._reconcile_drift_from_state(state, t2)
        return True

    def _is_current_media_snapshot(self, snapshot):
        if not isinstance(snapshot, dict):
            return False
        snap_item_id = str(snapshot.get('item_id') or '').strip()
        snap_title = str(snapshot.get('media_title') or '').strip()
        with self._lock:
            if snap_item_id and self.item_id and snap_item_id.casefold() != self.item_id.casefold():
                return False
            known_title = self._last_snapshot_media_title
        if callable(self._is_current_media):
            try:
                if not self._is_current_media(snapshot):
                    return False
            except Exception:
                return False
            return True
        if known_title and (not snap_title or snap_title != known_title):
            return False
        return True

    def _check_media_for_player_op(self, *, item_id='', generation=None):
        """Return ('ok', snap), ('unavailable', None), or ('aborted', None)."""

        with self._lock:
            if (self._retired
                    or (generation is not None and self._generation != generation)
                    or (item_id and self.item_id and item_id.casefold() != self.item_id.casefold())):
                return 'aborted', None
        try:
            snap = self._get_snapshot()
        except Exception:
            snap = None
        if snap is None:
            return 'unavailable', None
        if not isinstance(snap, dict) or not self._is_current_media_snapshot(snap):
            return 'aborted', None
        return 'ok', snap

    def _verify_current_media_for_player_op(self, *, item_id='', generation=None):
        status, snap = self._check_media_for_player_op(item_id=item_id, generation=generation)
        return snap if status == 'ok' else None

    def _wait_media_for_player_op(self, *, item_id='', generation=None, timeout_sec=ACK_STATE_TIMEOUT_SEC, started=None):
        """Verify media identity for a player op, retrying transient None snapshots within budget."""

        status, snap = self._check_media_for_player_op(item_id=item_id, generation=generation)
        if status != 'unavailable':
            return status, snap, started
        if started is None:
            started = time.monotonic()
        deadline = started + timeout_sec
        while True:
            observed = time.monotonic()
            if observed >= deadline:
                return 'unavailable', None, started
            time.sleep(min(0.05, deadline - observed))
            status, snap = self._check_media_for_player_op(item_id=item_id, generation=generation)
            if status != 'unavailable':
                return status, snap, started

    def _reconcile_drift_from_state(self, state, sent_utc_ms=None):
        """Converge small playback drift smoothly via mpv speed, or hard seek if >2s."""

        if not isinstance(state, dict):
            return False
        if bool(_field(state, 'IsPaused', False)) or bool(_field(state, 'WaitingForBuffer', False)):
            if self._speed_adjusted:
                self._reset_player_speed()
            return False

        now_mono = self._clock()
        state_event_id = str(_field(state, 'EventId', '') or '')
        with self._lock:
            if (self._mode != 'realtime' or self._last_snapshot_buffering
                    or self._applying_state or now_mono < self._suppress_until):
                return False
            sample_seq = self._snapshot_seq
            clock_offset_ms = self._clock_offset_ms if self._has_clock_offset else 0.0

        snap = None
        try:
            snap = self._get_snapshot()
        except Exception:
            snap = None
        if not isinstance(snap, dict) or not self._is_current_media_snapshot(snap):
            return False
        if snap.get('is_paused') or snap.get('is_buffering'):
            return False
        local_pos_sec = snap.get('position_sec')
        if local_pos_sec is None:
            return False

        unreported_dispatch = None
        with self._lock:
            if (self._snapshot_seq != sample_seq or self._applying_state
                    or self._mode != 'realtime' or self._last_snapshot_buffering
                    or now_mono < self._suppress_until):
                return False
            snap_sample_seq = snap.get('_sample_seq')
            if isinstance(snap_sample_seq, int) and snap_sample_seq <= self._last_sample_seq:
                return False
            if not self._is_current_media_snapshot(snap):
                return False

            if (self._has_local_snapshot
                    and self._last_snapshot_pos is not None
                    and self._last_snapshot_at is not None):
                local_elapsed = max(0.0, now_mono - self._last_snapshot_at)
                try:
                    local_rate = float(snap.get('playback_rate') or self._last_playback_rate or 1.0)
                except (TypeError, ValueError):
                    local_rate = 1.0
                if local_rate <= 0:
                    local_rate = 1.0
                expected_local_pos = self._last_snapshot_pos + (
                    0.0 if self._last_snapshot_paused else local_elapsed * local_rate
                )
                if (abs(float(local_pos_sec) - expected_local_pos) >= self._seek_threshold_sec
                        or bool(snap.get('is_paused', False)) != bool(self._last_snapshot_paused)):
                    # A local user seek/pause happened between snapshot polls; commit it
                    # atomically under the same lock so stale snapshots cannot race ahead.
                    unreported_dispatch = self._apply_local_snapshot_locked(
                        snap, now_mono, expected_seq=sample_seq,
                    )

            if unreported_dispatch is None:
                if self._pending_local_event_id:
                    if state_event_id and state_event_id == self._pending_local_event_id:
                        self._pending_local_event_id = None
                        self._local_action_guard_until = 0.0
                    elif now_mono < self._local_action_guard_until:
                        return False
                    else:
                        self._pending_local_event_id = None
                        self._local_action_guard_until = 0.0

        if unreported_dispatch is not None:
            self._dispatch_local_snapshot_side_effects(unreported_dispatch)
            return False

        pos_ms = max(0.0, float(_field(state, 'PositionMs', 0) or 0))
        rate = float(_field(state, 'PlaybackRate', 1.0) or 1.0)
        if rate <= 0:
            rate = 1.0
        server_utc_ms = float(_field(state, 'ServerUtcMs', 0) or 0)
        if server_utc_ms <= 0:
            return False

        est_server_now = float(self._utc_ms_clock()) + clock_offset_ms
        # Old v1 hosts send the last event's anchor. Only clamp network delay.
        sent = max(server_utc_ms, float(sent_utc_ms or 0))
        elapsed_ms = sent - server_utc_ms + max(0.0, min(MAX_EXTRAPOLATION_MS, est_server_now - sent))
        expected_ms = pos_ms + elapsed_ms * rate
        drift_ms = (float(local_pos_sec) * 1000.0) - expected_ms
        action, target_speed = compute_drift_correction(drift_ms)

        if action == 'none':
            if self._speed_adjusted:
                with self._player_lock:
                    with self._lock:
                        still_valid = (
                            self._snapshot_seq == sample_seq
                            and not self._pending_local_event_id
                            and not self._applying_state
                            and self._mode == 'realtime'
                            and self._speed_adjusted
                        )
                    if still_valid:
                        self._reset_player_speed()
            return False

        if action == 'speed':
            with self._player_lock:
                fresh_snap = self._verify_current_media_for_player_op()
                if fresh_snap is None or fresh_snap.get('is_paused') or fresh_snap.get('is_buffering'):
                    return False
                with self._lock:
                    if (self._snapshot_seq != sample_seq or self._pending_local_event_id
                            or self._applying_state or self._mode != 'realtime'
                            or now_mono < self._suppress_until):
                        return False
                    if abs(self._last_playback_rate - target_speed) < 0.005:
                        return False
                if mpv_set_speed(self._player, target_speed):
                    revert_speed = False
                    with self._lock:
                        if (self._snapshot_seq != sample_seq or self._pending_local_event_id
                                or self._applying_state or self._mode != 'realtime'
                                or self._last_snapshot_paused or self._last_snapshot_buffering):
                            revert_speed = True
                        else:
                            self._last_playback_rate = target_speed
                            self._speed_adjusted = True
                    if revert_speed:
                        self._reset_player_speed()
                        return False
                    logger.info(
                        f'ewt-realtime drift speed={target_speed:.3f} drift_ms={int(round(drift_ms))}'
                    )
                    return True
            return False

        # Large drift > 2000ms -> bounded single seek with 5s cooldown
        unreported_after_reset = None
        with self._player_lock:
            if self._speed_adjusted:
                with self._lock:
                    if (self._snapshot_seq != sample_seq or self._pending_local_event_id
                            or self._applying_state or self._mode != 'realtime'
                            or now_mono < self._suppress_until):
                        return False
                self._reset_player_speed()

            fresh_snap = self._verify_current_media_for_player_op()
            if fresh_snap is None or fresh_snap.get('is_paused') or fresh_snap.get('is_buffering'):
                return False
            fresh_pos = fresh_snap.get('position_sec')
            if fresh_pos is None:
                return False

            with self._lock:
                if (self._snapshot_seq != sample_seq or self._pending_local_event_id
                        or self._applying_state or self._mode != 'realtime'
                        or now_mono < self._suppress_until):
                    return False
                if now_mono - self._last_drift_seek_at < DRIFT_HARD_SEEK_COOLDOWN_SEC:
                    return False
                if (self._has_local_snapshot
                        and self._last_snapshot_pos is not None
                        and self._last_snapshot_at is not None):
                    check_now = self._clock()
                    local_elapsed = max(0.0, check_now - self._last_snapshot_at)
                    try:
                        local_rate = float(fresh_snap.get('playback_rate') or self._last_playback_rate or 1.0)
                    except (TypeError, ValueError):
                        local_rate = 1.0
                    if local_rate <= 0:
                        local_rate = 1.0
                    expected_local_pos = self._last_snapshot_pos + (
                        0.0 if self._last_snapshot_paused else local_elapsed * local_rate
                    )
                    if (abs(float(fresh_pos) - expected_local_pos) >= self._seek_threshold_sec
                            or bool(fresh_snap.get('is_paused', False)) != bool(self._last_snapshot_paused)):
                        unreported_after_reset = self._apply_local_snapshot_locked(
                            fresh_snap, check_now, expected_seq=sample_seq,
                        )
                if unreported_after_reset is None:
                    self._applying_state = True
                    self._last_drift_seek_at = now_mono
                    target_sec = max(0.0, expected_ms / 1000.0)
                    self._suppress_until = now_mono + self._echo_suppress_sec
                    self._suppressed_paused = False
                    self._suppressed_position_sec = target_sec
                    self._snapshot_seq += 1

            if unreported_after_reset is None:
                try:
                    if mpv_seek(self._player, target_sec, exact=True):
                        logger.info(
                            f'ewt-realtime drift seek target_ms={int(round(expected_ms))} '
                            f'drift_ms={int(round(drift_ms))}'
                        )
                        return True
                    return False
                finally:
                    with self._lock:
                        self._applying_state = False

        self._dispatch_local_snapshot_side_effects(unreported_after_reset)
        return False

    def _handle_switch_item(self, payload, *, ws=None, generation=None):
        if not isinstance(payload, dict) or not callable(self._switch_item_handler):
            return False
        target_item_id = str(_field(payload, 'ItemId', '') or '').strip()
        if not target_item_id:
            return False
        target_source_id = str(_field(payload, 'MediaSourceId', '') or '').strip()
        start_ms = max(0, int(_field(payload, 'StartPositionMs', 0) or 0))
        is_paused = bool(_field(payload, 'IsPaused', False))

        with self._lock:
            if self._mode != 'realtime' or self._is_primary or self._retired:
                return False
            self._mode = 'waiting'
            self._last_pong_seq = self._ping_seq
            self._snapshot_seq += 1
        self._reset_player_speed()
        ok = False
        try:
            ok = bool(self._switch_item_handler(
                item_id=target_item_id,
                media_source_id=target_source_id,
                start_position_ms=start_ms,
                is_paused=is_paused,
            ))
        except Exception:
            ok = False

        if ok:
            with self._lock:
                if self._retired or (generation is not None and self._generation != generation):
                    return False
                self.item_id = target_item_id
                if target_source_id:
                    self.media_source_id = target_source_id
            self.on_ws_connected(ws=ws, generation=generation)
            logger.info('ewt-realtime remote switch_item ok')
        else:
            with self._lock:
                if self._retired or (generation is not None and self._generation != generation):
                    return False
            self.on_stop(reason='switch_failed', ws=ws, generation=generation)
            logger.info('ewt-realtime remote switch_item failed')
        return ok

    def _handle_server_ack(self, payload):
        accepted = bool(_field(payload, 'Accepted', False))
        rev = _field(payload, 'Revision')
        event_id = str(_field(payload, 'EventId', '') or '')
        with self._lock:
            if accepted and isinstance(rev, (int, float)) and int(rev) > self._revision:
                self._revision = int(rev)
            if self._pending_local_event_id and event_id and event_id == self._pending_local_event_id:
                self._pending_local_event_id = None
                self._local_action_guard_until = 0.0
        return True

    def _handle_state(self, payload, *, ws=None, generation=None):
        if not isinstance(payload, dict):
            return False
        rev = int(_field(payload, 'Revision', 0) or 0)
        action = str(_field(payload, 'Action', '') or '').lower()
        event_id = str(_field(payload, 'EventId', '') or '')
        item_id = str(_field(payload, 'ItemId', '') or '')
        pos_ms = max(0.0, float(_field(payload, 'PositionMs', 0) or 0))
        is_paused = bool(_field(payload, 'IsPaused', False))
        rate = float(_field(payload, 'PlaybackRate', 1.0) or 1.0)
        if rate <= 0:
            rate = 1.0
        server_utc_ms = float(_field(payload, 'ServerUtcMs', 0) or 0)

        with self._lock:
            if self.item_id and item_id and item_id.lower() != self.item_id.lower():
                return False
            if not item_id or not event_id or rev <= 0:
                return False
            if action == 'activate' and self._mode == 'realtime' and rev < self._revision and server_utc_ms <= self._last_state_ms:
                return False
            if action != 'activate' and rev < self._revision:
                return False
            if action != 'activate' and self._mode != 'realtime':
                return False
            clock_offset_ms = self._clock_offset_ms if self._has_clock_offset else 0.0
            fallback_pos = self._last_snapshot_pos
            fallback_paused = self._last_snapshot_paused

        initial_timeout = (
            ACK_SEEK_TIMEOUT_SEC
            if action in ('seek', 'activate', 'resync', 'buffer_resume')
            else ACK_STATE_TIMEOUT_SEC
        )
        op_started = None
        pre_status, current_snap, op_started = self._wait_media_for_player_op(
            item_id=item_id, generation=generation, timeout_sec=initial_timeout, started=op_started,
        )
        if pre_status == 'aborted':
            return False

        target_ms = pos_ms
        if not is_paused and server_utc_ms > 0:
            est_server_now = float(self._utc_ms_clock()) + clock_offset_ms
            elapsed_ms = max(0.0, min(MAX_EXTRAPOLATION_MS, est_server_now - server_utc_ms))
            target_ms = pos_ms + elapsed_ms * rate
        target_sec = max(0.0, target_ms / 1000.0)

        current_pos = (
            float(current_snap.get('position_sec'))
            if isinstance(current_snap, dict) and current_snap.get('position_sec') is not None
            else None
        )
        current_paused = (
            bool(current_snap.get('is_paused'))
            if isinstance(current_snap, dict) and isinstance(current_snap.get('is_paused'), bool)
            else None
        )
        baseline_pos = current_pos if current_pos is not None else fallback_pos
        baseline_paused = current_paused if current_paused is not None else fallback_paused

        need_seek = (
            action in ('seek', 'activate', 'resync', 'buffer_resume')
            or current_pos is None
            or abs(current_pos - target_sec) >= DEFAULT_REMOTE_SEEK_EPSILON_SEC
        )
        need_pause_change = current_paused is None or current_paused != is_paused
        op_timeout = ACK_SEEK_TIMEOUT_SEC if need_seek else ACK_STATE_TIMEOUT_SEC

        if pre_status == 'unavailable':
            # Re-check with full seek budget if need_seek widened the timeout.
            if op_timeout > initial_timeout:
                pre_status, current_snap, op_started = self._wait_media_for_player_op(
                    item_id=item_id, generation=generation, timeout_sec=op_timeout, started=op_started,
                )
                if pre_status == 'aborted':
                    return False
                if pre_status == 'ok':
                    current_pos = (
                        float(current_snap.get('position_sec'))
                        if current_snap.get('position_sec') is not None
                        else None
                    )
                    current_paused = (
                        bool(current_snap.get('is_paused'))
                        if isinstance(current_snap.get('is_paused'), bool)
                        else None
                    )
                    baseline_pos = current_pos if current_pos is not None else fallback_pos
                    baseline_paused = current_paused if current_paused is not None else fallback_paused
                    need_seek = (
                        action in ('seek', 'activate', 'resync', 'buffer_resume')
                        or current_pos is None
                        or abs(current_pos - target_sec) >= DEFAULT_REMOTE_SEEK_EPSILON_SEC
                    )
                    need_pause_change = current_paused is None or current_paused != is_paused

        now = self._clock()
        with self._lock:
            if (self._retired or (generation is not None and self._generation != generation)
                    or (self.item_id and item_id and item_id.lower() != self.item_id.lower())):
                return False
            if action != 'activate' and (rev < self._revision or self._mode != 'realtime'):
                return False
            if pre_status == 'ok' and not self._is_current_media_snapshot(current_snap):
                return False
            self._room_id = _field(payload, 'RoomId', self._room_id)
            self._last_state_ms = max(self._last_state_ms, server_utc_ms)
            self._mode = 'realtime'
            if rev > 0:
                self._revision = rev
            self._local_action_guard_until = 0.0
            self._pending_local_event_id = None
            if pre_status == 'ok':
                self._suppress_until = now + self._echo_suppress_sec
                self._suppressed_paused = is_paused
                self._suppressed_position_sec = target_sec
            self._snapshot_seq += 1
            state_commit_seq = self._snapshot_seq

        def _abort_state_apply():
            with self._lock:
                same_playback = (
                    not self._retired
                    and (generation is None or self._generation == generation)
                    and (not item_id or not self.item_id or item_id.casefold() == self.item_id.casefold())
                    and self._snapshot_seq == state_commit_seq
                )
                if same_playback:
                    self._suppress_until = 0.0
                    self._suppressed_paused = None
                    self._suppressed_position_sec = None
                    self._snapshot_seq += 1
            return False

        applied = True
        error = None
        seek_applied = False
        pause_applied = False
        if pre_status == 'unavailable':
            applied = False
            error = 'snapshot_unavailable'
        else:
            with self._player_lock:
                if is_paused and self._speed_adjusted:
                    st, _, op_started = self._wait_media_for_player_op(
                        item_id=item_id, generation=generation, timeout_sec=op_timeout, started=op_started,
                    )
                    if st == 'aborted':
                        return _abort_state_apply()
                    if st == 'unavailable':
                        applied = False
                        error = 'snapshot_unavailable'
                    else:
                        self._reset_player_speed()

                try:
                    if applied and need_seek:
                        st, _, op_started = self._wait_media_for_player_op(
                            item_id=item_id, generation=generation, timeout_sec=op_timeout, started=op_started,
                        )
                        if st == 'aborted':
                            return _abort_state_apply()
                        if st == 'unavailable':
                            applied = False
                            error = 'snapshot_unavailable'
                        elif not mpv_seek(self._player, target_sec, exact=True):
                            applied = False
                            error = 'seek_failed'
                        else:
                            seek_applied = True
                    if applied and need_pause_change:
                        st, _, op_started = self._wait_media_for_player_op(
                            item_id=item_id, generation=generation, timeout_sec=op_timeout, started=op_started,
                        )
                        if st == 'aborted':
                            return _abort_state_apply()
                        if st == 'unavailable':
                            applied = False
                            error = 'snapshot_unavailable'
                        elif not mpv_set_pause(self._player, is_paused):
                            applied = False
                            error = 'pause_failed'
                        else:
                            pause_applied = True
                except Exception:
                    applied = False
                    error = 'player_exception'

        # mpv can accept a command before its property snapshot changes. Keep
        # the wait bounded and never acknowledge a previous playback generation.
        started = op_started if op_started is not None else time.monotonic()
        deadline = started + op_timeout
        after_snap = None
        while True:
            with self._lock:
                if (self._retired or (generation is not None and self._generation != generation)
                        or (item_id and item_id.casefold() != self.item_id.casefold())):
                    return _abort_state_apply()
            try:
                after_snap = self._get_snapshot()
            except Exception:
                after_snap = None
            if isinstance(after_snap, dict) and not self._is_current_media_snapshot(after_snap):
                return _abort_state_apply()
            if not applied:
                break
            observed = time.monotonic()
            if (after_snap and after_snap.get('position_sec') is not None
                    and after_snap.get('is_paused') == is_paused):
                # A delayed read may show the landing frame or an already moving player.
                advance = (observed - started) * rate if need_seek and not is_paused else 0.0
                delta = after_snap['position_sec'] - target_sec
                if -ACK_POSITION_TOLERANCE_SEC <= delta <= advance + ACK_POSITION_TOLERANCE_SEC:
                    break
            if observed >= deadline:
                applied = False
                error = 'state_unconfirmed'
                break
            time.sleep(min(0.05, deadline - observed))

        if isinstance(after_snap, dict) and not self._is_current_media_snapshot(after_snap):
            return _abort_state_apply()
        has_after_pos = isinstance(after_snap, dict) and after_snap.get('position_sec') is not None
        has_after_paused = isinstance(after_snap, dict) and isinstance(after_snap.get('is_paused'), bool)
        if has_after_pos:
            actual_pos_sec = max(0.0, float(after_snap.get('position_sec')))
        elif seek_applied:
            actual_pos_sec = target_sec
        elif baseline_pos is not None:
            actual_pos_sec = max(0.0, float(baseline_pos))
        else:
            actual_pos_sec = 0.0
        if has_after_paused:
            actual_paused = bool(after_snap.get('is_paused'))
        elif applied or pause_applied:
            actual_paused = is_paused
        elif baseline_paused is not None:
            actual_paused = bool(baseline_paused)
        else:
            actual_paused = False
        actual_pos_ms = int(round(actual_pos_sec * 1000))
        with self._lock:
            same_playback = (
                not self._retired
                and (generation is None or self._generation == generation)
                and (not item_id or not self.item_id or item_id.casefold() == self.item_id.casefold())
                and self._snapshot_seq == state_commit_seq
            )
            if not same_playback:
                return False
            if not applied:
                self._suppress_until = 0.0
                self._suppressed_paused = None
                self._suppressed_position_sec = None
            if has_after_pos and has_after_paused:
                self._last_snapshot_pos = actual_pos_sec
                self._last_snapshot_paused = actual_paused
                self._last_snapshot_at = self._clock()
                after_sample_seq = after_snap.get('_sample_seq')
                if isinstance(after_sample_seq, int) and after_sample_seq > self._last_sample_seq:
                    self._last_sample_seq = after_sample_seq
            else:
                self._last_snapshot_pos = None
                self._last_snapshot_paused = None
                self._last_snapshot_at = None
                self._has_local_snapshot = False
            self._snapshot_seq += 1

        self._send_v1(
            MSG_ACK,
            {
                'protocolVersion': PROTOCOL_VERSION,
                'eventId': event_id,
                'revision': rev,
                'applied': applied,
                'actualPositionMs': actual_pos_ms,
                'actualPaused': actual_paused,
                'error': error,
                'clientSentUtcMs': self._utc_ms_clock(),
            },
            ws=ws,
            generation=generation,
        )
        logger.info(
            f'ewt-realtime state applied={str(applied).lower()} '
            f'rev={rev} action={action} target_ms={int(round(target_ms))} '
            f'paused={str(is_paused).lower()}'
        )
        return applied

    def _handle_fallback(self, payload):
        reason = str(_field(payload, 'Reason', 'server_fallback') or 'server_fallback')
        rev = int(_field(payload, 'Revision', 0) or 0)
        reset_rate = bool(_field(payload, 'ResetPlaybackRate', True))
        with self._lock:
            if rev > self._revision:
                self._revision = rev
            if reason in ('connection_replaced', 'command_failed', 'ack_timeout'):
                self._retired = True
            if reason in ('room_deleted', 'member_left'):
                self._room_id = None
                self._is_primary = False
            self._last_state_ms = max(self._last_state_ms, _field(payload, 'ServerUtcMs', 0) or 0)
            self._last_pong_seq = self._ping_seq
            do_reset = self._enter_fallback_locked(reason, reset_rate=reset_rate)
        if do_reset:
            self._reset_player_speed()
        logger.info(f'ewt-realtime fallback reason={reason} rev={rev}')
        return True

    def _enter_fallback_locked(self, reason, *, reset_rate=True):
        was_active = self._mode == 'realtime'
        self._mode = 'fallback'
        self._peer_connected = False
        self._suppress_until = 0.0
        self._suppressed_paused = None
        self._suppressed_position_sec = None
        self._local_action_guard_until = 0.0
        self._pending_local_event_id = None
        self._snapshot_seq += 1
        return bool(reset_rate and (was_active or self._speed_adjusted))

    def _reset_player_speed(self):
        with self._player_lock:
            try:
                mpv_set_speed(self._player, 1.0)
                with self._lock:
                    self._last_playback_rate = 1.0
                    self._speed_adjusted = False
            except Exception:
                pass
