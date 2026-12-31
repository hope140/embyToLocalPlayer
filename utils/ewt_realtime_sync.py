"""Watch Together v2. The socket owns no player calls.

The existing command worker drains a single replaceable target. Observations
and user intent come from the ordinary HTTP reporter's monotonic mpv samples.
All times on the wire are milliseconds; local deadlines use monotonic seconds.
"""
import json
import math
import threading
import time
import uuid
from dataclasses import dataclass, field

from utils.players import mpv_seek, mpv_set_pause, mpv_set_speed


PREFIX = 'WatchTogetherV2'
MSG_REGISTER = PREFIX + 'Register'
MSG_INVITE = PREFIX + 'Invite'
MSG_REPORT = PREFIX + 'Report'
MSG_INTENT = PREFIX + 'Intent'
MSG_TARGET = PREFIX + 'Target'
MSG_REVOKE = PREFIX + 'Revoke'
INBOUND = {name.casefold() for name in (MSG_INVITE, MSG_TARGET, MSG_REVOKE)}
PERIOD = 2.5
BIND_TIMEOUT = 30.0
LEASE = 10.0
SEEK_TRIGGER_MS = 350
LANDING_MS = 1250
MAX_SEEK = 15.0
MAX_LOAD = 25.0
DRIFT_COOLDOWN = 5.0


def is_ewt_realtime_message_type(message_type):
    return str(message_type or '').strip().casefold() in INBOUND


def compute_drift_correction(drift_ms):
    if abs(drift_ms) <= 200:
        return 'none', 1.0
    if abs(drift_ms) <= 2000:
        return 'speed', max(.94, min(1.06, round(1 - drift_ms / 10000, 3)))
    return 'seek', 1.0


def _milliseconds(seconds):
    return max(0, int(seconds * 1000 + .5))


def _number(value):
    return type(value) in (int, float) and 0 <= value <= 2**53 - 1


def _same(a, b):
    return a.casefold() == b.casefold()


@dataclass(frozen=True)
class _Sample:
    at: float
    ms: int
    paused: bool
    buffering: bool
    speed: float
    title: str
    seq: int
    state_known: bool

    @staticmethod
    def read(snapshot, now):
        if not isinstance(snapshot, dict):
            return None
        pos, rate = snapshot.get('position_sec'), snapshot.get('playback_rate', 1)
        if not _number(pos) or not _number(rate) or rate <= 0:
            return None
        return _Sample(now, _milliseconds(pos), bool(snapshot.get('is_paused')),
                       bool(snapshot.get('is_buffering')), rate,
                       str(snapshot.get('media_title') or '').strip(),
                       int(snapshot.get('_sample_seq') or 0),
                       type(snapshot.get('is_paused')) is bool and type(snapshot.get('is_buffering')) is bool)

    def projected(self, now):
        if self.paused or self.buffering:
            return self.ms
        return self.ms + _milliseconds((now - self.at) * self.speed)

    def change_from(self, previous, threshold):
        if not previous or previous.buffering or self.buffering:
            return None
        if self.paused != previous.paused:
            return 'pause' if self.paused else 'play'
        # A late sample can fall behind the clock without a backward seek.
        drift = self.ms - previous.projected(self.at)
        if drift >= threshold or (self.ms < previous.ms and drift <= -threshold):
            return 'seek'
        if abs(self.speed - previous.speed) >= .001:
            return 'setRate'
        return None


@dataclass(frozen=True)
class _Goal:
    rev: int
    media_rev: int
    item: str
    source: str
    position: int
    anchor: int
    intent: str
    hold: str
    rate: float
    received: float
    origin: tuple

    @property
    def paused(self):
        return self.intent == 'pause' or bool(self.hold)

    @property
    def buffer_hold(self):
        return self.intent == 'play' and self.hold == 'buffering'

    @staticmethod
    def _origin_key(data):
        origin = data.get('origin')
        if not isinstance(origin, dict) or type(data.get('isprimary')) is not bool:
            return None
        origin = {str(k).casefold(): v for k, v in origin.items()}
        member, seq = origin.get('member'), origin.get('seq')
        if member in ('primary', 'peer') and type(seq) is int and seq > 0 and _number(seq):
            return member, seq, data['isprimary']
        return None

    @classmethod
    def parse(cls, data, now):
        if not all(_number(data.get(k)) for k in ('rev', 'mediarev', 'anchorms', 'anchorserverms')):
            return None
        rev, media = data['rev'], data['mediarev']
        item, source = data.get('itemid'), data.get('mediasourceid') or ''
        rate, intent = data.get('baserate', 1), data.get('intent')
        hold = data.get('hold') or ''
        if (not 0 < media <= rev or not isinstance(item, str) or not item.strip()
                or not isinstance(source, str) or not _number(rate) or not .25 <= rate <= 4
                or intent not in ('play', 'pause') or hold not in ('', 'loading', 'buffering', 'resync')):
            return None
        return cls(rev, media, item, source, data['anchorms'], data['anchorserverms'],
                   intent, hold, rate, now, cls._origin_key(data))

    def projected(self, now, offset):
        elapsed = 0 if self.paused else max(0, now * 1000 + offset - self.anchor)
        return int(self.position + elapsed * self.rate + .5)

    def matches(self, item, source):
        return _same(self.item, item) and (not self.source or _same(self.source, source))


@dataclass(frozen=True)
class _Operation:
    goal: _Goal
    kind: str
    value: float
    deadline: float
    start_seq: int

    def observed(self, s, offset):
        if self.kind == 'pause':
            return s.paused == self.value
        if self.kind == 'speed':
            return abs(s.speed - self.value) < .001
        # mpv may either freeze while loading or continue after the seek.
        return min(abs(s.ms - self.value),
                   abs(s.ms - self.goal.projected(s.at, offset))) <= LANDING_MS


@dataclass
class _Binding:
    room: str
    invite: str
    primary: bool
    expires: float
    epoch: str = ''
    seq: int = 0
    applied: int = 0
    accepted: int = 0
    pending_intent: int = 0
    target: _Goal = None
    clock_update: bool = False
    sample: _Sample = None
    rate: float = 1.
    initial_rate: float = None
    owned_rate: float = None
    # The playback instance whose pause was introduced solely for a room hold.
    held_playback: str = ''
    offset: float = None
    clock_measured: bool = False
    slow_echo: tuple = None
    last_echo: int = 0
    buffered_seq: int = 0
    sent: dict = field(default_factory=dict)
    last_report: float = -math.inf
    phase: str = 'idle'
    failure: str = ''
    operation: _Operation = None
    last_drift_seek: float = -math.inf
    previous_drift: float = 0
    loading: bool = False
    # Only an activation or a new mediaRev may open a different file.
    loaded_rev: int = 0

    @property
    def awaiting_recovery_echo(self):
        return self.buffered_seq > 0 and self.last_echo <= self.buffered_seq


class EwtRealtimeSyncClient:
    def __init__(self, *, device_id, send_ws_message, get_snapshot, item_id='',
                 media_source_id='', play_session_id='', session_id='', client_tag='etlp-mpv',
                 player=None, switch_item_handler=None, is_current_media=None,
                 clock=None, enabled=True, seek_threshold_sec=1.5):
        self.enabled = bool(enabled)
        self.device_id = str(device_id or '')
        self.item_id = str(item_id or '')
        self.media_source_id = str(media_source_id or '')
        self.play_session_id = str(play_session_id or '')
        self.session_id = str(session_id or '')
        self.client_tag = client_tag
        self._playback = uuid.uuid4().hex
        self._send_ws_message = send_ws_message
        self._get_snapshot = get_snapshot
        self._player = player
        self._switch = switch_item_handler
        self._media_matches = is_current_media
        self._clock = clock or time.monotonic
        self._threshold = _milliseconds(seek_threshold_sec)
        self._lock = threading.RLock()
        self._writer = threading.RLock()
        self._worker = threading.Lock()
        self._dirty = threading.Event()
        self._connection = None
        self._binding = None
        self._cleanup = None
        self._pending_pause = None
        self._last_snapshot_media_title = ''
        self._sample_seq = 0

    @property
    def mode(self):
        with self._lock:
            b = self._binding
            return 'realtime' if b and b.epoch else ('binding' if b else 'idle')

    @property
    def is_realtime_active(self):
        return self.mode == 'realtime'

    @property
    def is_primary(self):
        with self._lock:
            return bool(self._binding and self._binding.primary)

    @property
    def revision(self):
        with self._lock:
            b = self._binding
            return b.target.rev if b and b.target else 0

    def _connected(self, ws, generation):
        return self._connection is not None and (
            (ws is None or ws is self._connection[0])
            and (generation is None or generation == self._connection[1]))

    def _out(self, kind, data, b=None):
        # Serialize sequence allocation and send. Never hold the state lock over IPC.
        with self._writer:
            with self._lock:
                if self._connection is None or (b and b is not self._binding):
                    return False
                ws, generation = self._connection
                if kind == MSG_REPORT and data['phase'] == 'released':
                    # Commit the withdrawal with the sequence reservation so
                    # a first target cannot start playback during the send.
                    if b.target:
                        return False
                    self._release(stopped=True)
                    if self._clock() >= b.expires:
                        return False
                if b:
                    b.seq += 1
                    data.update(roomId=b.room, inviteId=b.invite, epoch=b.epoch, seq=b.seq)
                    if kind == MSG_INTENT:
                        b.pending_intent = b.seq
                    else:
                        b.last_report = self._clock()
                        if data.get('buffering'):
                            b.buffered_seq = b.seq
                        b.sent[b.seq] = b.last_report
                        while len(b.sent) > 32:
                            del b.sent[next(iter(b.sent))]
                        data['clientSendMs'] = _milliseconds(b.last_report)
            try:
                frame = {'MessageType': kind, 'Data': json.dumps(
                    dict(version=2, **data), separators=(',', ':'), allow_nan=False)}
                sent = bool(self._send_ws_message(frame, ws=ws, generation=generation))
            except Exception:
                sent = False
            if not sent and kind == MSG_REPORT:
                with self._lock:
                    b.sent.pop(data['seq'], None)
            return sent

    def _report(self, b, *, withdraw=False):
        with self._writer:
            with self._lock:
                if b is not self._binding:
                    return False
                # Do not present a stale position as fresh during a long file load.
                s = None if withdraw else b.sample
                if s and self._clock() - s.at >= LEASE:
                    s = None
                goal = b.target
                payload = dict(playbackId=self._playback, playSessionId=self.play_session_id,
                               itemId=self.item_id, mediaSourceId=self.media_source_id,
                               mediaRev=goal.media_rev if b.failure and goal else b.loaded_rev,
                               receivedRev=goal.rev if goal else 0,
                               appliedRev=b.applied, phase='released' if withdraw else b.phase,
                               positionMs=s.ms if s else None, paused=s.paused if s else False,
                               buffering=bool(s and s.buffering), baseRate=b.rate, canSetRate=True,
                               sampleAgeMs=_milliseconds(self._clock() - s.at) if s else 0)
                if b.failure:
                    payload['reason'] = b.failure
            return self._out(MSG_REPORT, payload, b)

    def _intent(self, b, action, *, expected_goal=None, **fields):
        with self._lock:
            if self._binding is not b or not b.target:
                return False
            if expected_goal is not None and b.target is not expected_goal:
                return False
            fields.setdefault('playbackId', self._playback)
            data = dict(action=action, baseRev=b.target.rev, mediaRev=b.target.media_rev, **fields)
        sent = self._out(MSG_INTENT, data, b)
        if not sent and action != 'stop':
            # Report echoes cannot acknowledge a lost intent. Stop callers
            # already release with their own playback cleanup rules.
            with self._lock:
                if self._binding is b:
                    self._release()
        return sent

    def _release(self, pause=False, stopped=False):
        b = self._binding
        self._binding = None
        # A reconnect or replacement invitation invalidates an earlier pause
        # even if the replacement goes dormant before cleanup runs.
        self._pending_pause = object() if pause else None
        if not b:
            return
        # Returning a temporary hold is independent of authority to introduce
        # a new pause, which can expire while the command worker is busy.
        release_hold = (not stopped and b.held_playback == self._playback and not b.loading
                        and b.target.intent == 'play' and b.target.media_rev == b.loaded_rev)
        if pause or release_hold or (b.owned_rate is not None and b.loaded_rev):
            self._cleanup = (self._playback, b, release_hold, self._pending_pause)
            self._dirty.set()

    def on_ws_connected(self, ws=None, generation=None, snapshot=None):
        if not self.enabled:
            return False
        with self._lock:
            if self._connection == (ws, generation):
                return False
            self._release()
            self._connection = (ws, generation)
        return self._out(MSG_REGISTER, dict(deviceId=self.device_id, sessionId=self.session_id,
                                           clientTag=self.client_tag))

    def on_ws_disconnected(self, generation=None):
        with self._lock:
            if not self._connected(None, generation):
                return False
            self._connection = None
            self._release()
        return True

    def on_stop(self, reason='playback_stopped', ws=None, generation=None):
        with self._lock:
            if not self._connected(ws, generation) or not self._binding:
                return False
            b = self._binding
            waiting = b.target is None
        if waiting:
            sent = self._report(b, withdraw=True)
            with self._lock:
                if b is not self._binding:
                    return sent
            # A target arrived before we reserved the withdrawal.
        sent = self._intent(b, 'stop', reason=reason)
        with self._lock:
            if b is self._binding:
                self._release(stopped=True)
        return sent

    def on_ws_tick(self, ws=None, generation=None, now=None):
        now = self._clock() if now is None else now
        with self._lock:
            b = self._binding
            if not b or not self._connected(ws, generation):
                return False
            if now >= b.expires:
                self._release()
                return False
            if now - b.last_report < PERIOD:
                return False
        return self._report(b)

    def _echo(self, b, d, now):
        seq = d.get('echoreportseq', 0)
        if not _number(seq) or seq <= b.last_echo or seq not in b.sent:
            return
        sent = b.sent[seq]
        if not 0 <= sent <= now or now - sent >= LEASE:
            return
        b.last_echo = seq
        b.expires = sent + LEASE
        t1, t2 = d.get('serverreceivems'), d.get('serversendms')
        if not (_number(t1) and _number(t2) and t2 >= t1):
            return
        # Compare in the same integer milliseconds as clientSendMs. Subtracting
        # floating-point seconds first can reject a sample exactly at the limit.
        t0, t3 = _milliseconds(sent), _milliseconds(now)
        delay = (t3 - t0) - (t2 - t1)
        if not -2 <= delay <= PERIOD * 1000:
            return
        sample = ((t1 - t0) + (t2 - t3)) / 2
        if delay <= 1500:
            b.offset = sample if b.offset is None else .75 * b.offset + .25 * sample
        elif b.clock_measured:
            return
        else:
            # A pair of independent slow echoes may replace the initial
            # server-send fallback once, never an established measurement.
            prior = b.slow_echo
            if prior and t0 - prior[0] < 1000:
                return
            if not prior or t0 - prior[0] >= LEASE * 1000 or abs(sample - prior[1]) > 200:
                b.slow_echo = (t0, sample)
                return
            b.offset = (prior[1] + sample) / 2
        b.clock_measured = True
        b.slow_echo = None

    def offer_message(self, message_type, payload, *, ws=None, generation=None):
        """Socket thread: validate and replace the slot, never wait on mpv."""
        if not self.enabled or not isinstance(payload, dict):
            return False
        d = {str(k).casefold(): v for k, v in payload.items()}
        kind = str(message_type).casefold()
        if kind not in INBOUND or d.get('version') != 2:
            return False
        now = self._clock()
        with self._lock:
            if not self._connected(ws, generation):
                return False
            b = self._binding
            room, invite = d.get('roomid'), d.get('inviteid')
            if kind == MSG_INVITE.casefold():
                if d.get('mode') == 'dormant':
                    self._release()
                    return True
                if d.get('mode') != 'bind' or not room or not invite:
                    return False
                if b and (room, invite) == (b.room, b.invite):
                    return True
                self._release()
                self._binding = _Binding(room, invite, d.get('isprimary') is True, expires=now + BIND_TIMEOUT)
            elif not b or (room, invite) != (b.room, b.invite):
                return False
            elif kind == MSG_REVOKE.casefold():
                if b.epoch != (d.get('epoch') or ''):
                    return False
                pause = (d.get('pause') is True and now < b.expires and not b.loading
                         and b.target is not None and b.target.media_rev == b.loaded_rev
                         and b.target.matches(self.item_id, self.media_source_id))
                self._release(pause=pause)
            else:
                epoch = d.get('epoch')
                if now >= b.expires or not epoch or (b.epoch and epoch != b.epoch):
                    return False
                goal = _Goal.parse(d, now)
                if not goal or (b.target and (goal.rev < b.target.rev or goal.media_rev < b.target.media_rev)):
                    return False
                if b.target and goal.media_rev == b.target.media_rev and not _same(goal.item, b.target.item):
                    return False
                if not b.epoch:
                    if goal.matches(self.item_id, self.media_source_id):
                        b.loaded_rev = goal.media_rev
                    elif not (goal.rev == goal.media_rev == 1 and goal.hold == 'resync'
                              and not b.primary and d.get('isprimary') is False):
                        return False
                    # Explicit peer resync starts at loaded_rev=0. The normal
                    # media change path advances it only after mpv confirms.
                    b.expires = now + LEASE
                self._echo(b, d, now)
                if b.target is None or goal.rev > b.target.rev:
                    # Check continuity before this frame can acknowledge a pending input.
                    b.clock_update = self._is_clock_update(b, goal)
                    b.epoch = epoch
                    b.target = goal
                    if goal.intent == 'pause':
                        b.held_playback = ''
                    b.primary = d.get('isprimary') is True
                    if b.offset is None:
                        server_ms = d.get('serversendms', goal.anchor)
                        b.offset = (server_ms if _number(server_ms) else goal.anchor) - now * 1000
                accepted = d.get('acceptedseq', 0)
                if _number(accepted):
                    b.accepted = max(b.accepted, min(accepted, b.seq))
            self._dirty.set()
            return True

    def handle_message(self, message_type, payload, *, ws=None, generation=None):
        if not self.offer_message(message_type, payload, ws=ws, generation=generation):
            return False
        return self.pump()

    def _current(self, b, goal=None):
        return (self._binding is b and self._clock() < b.expires and
                (goal is None or (b.target is goal and b.accepted >= b.pending_intent)))

    def _current_sample(self, b, goal, playback, s):
        return (self._current(b, goal) and playback == self._playback and
                (not s.seq or s.seq >= self._sample_seq))

    def _sample(self, raw, now):
        s = _Sample.read(raw, now)
        if not s or (self._media_matches and not self._media_matches(raw)):
            return None
        if self._last_snapshot_media_title and s.title != self._last_snapshot_media_title:
            return None
        if s.seq and s.seq < self._sample_seq:
            return None
        if s.seq:
            self._sample_seq = s.seq
        if s.title:
            self._last_snapshot_media_title = s.title
        return s

    def _read(self, b, goal):
        raw = self._get_snapshot()
        with self._lock:
            if not self._current(b, goal):
                return None
            return self._sample(raw, self._clock())

    def _cleanup_player(self, cleanup):
        playback, old, release_hold, pending_pause = cleanup

        def current_sample(raw):
            if self._playback != playback or self._binding is not None and self._binding.target:
                return None
            s = self._sample(raw, self._clock())
            return s if s and old.sample and old.sample.title == s.title else None

        if old.owned_rate is not None:
            raw = self._get_snapshot()
            with self._lock:
                s = current_sample(raw)
            if not s:
                return
            if abs(s.speed - old.owned_rate) < .001:
                mpv_set_speed(self._player, old.initial_rate or 1.)
        if not release_hold and pending_pause is None:
            return
        # A speed restoration or native read can outlive the original lease.
        raw = self._get_snapshot()
        with self._lock:
            s = current_sample(raw)
            if not s:
                return
            pause = (pending_pause is not None and pending_pause is self._pending_pause
                     and self._connection is not None and self._binding is None and self._clock() < old.expires)
        if (pause or release_hold) and s.paused != pause:
            mpv_set_pause(self._player, pause)

    def on_item_changed(self, item_id, media_source_id='', snapshot=None, ws=None, generation=None):
        with self._writer:
            with self._lock:
                if self._connection and not self._connected(ws, generation):
                    return False
                old_playback = self._playback
                self._change_media(item_id, media_source_id)
                b = self._binding
                if not b:
                    return False
                # The HTTP bridge has committed this media already. Its last
                # published sample still belongs to the previous episode.
                b.sample = _Sample.read(snapshot, self._clock())
                self._last_snapshot_media_title = b.sample.title if b.sample else ''
                if not b.target:
                    self._dirty.set()
                    return False
                if b.primary:
                    s = b.sample
                    data = dict(itemId=self.item_id, mediaSourceId=self.media_source_id,
                                positionMs=s.ms if s else 0, paused=bool(s and s.paused))
                else:
                    # The peer already opened a personal file. Drop ownership
                    # before sending stop, which may itself disconnect the socket.
                    b.owned_rate = None
                    data = None
            if data is None:
                sent = self._intent(b, 'stop', reason='different_item', playbackId=old_playback)
                with self._lock:
                    if self._binding is b:
                        self._release()
                return sent
            return self._intent(b, 'select', **data)

    def _change_media(self, item_id, source):
        self.item_id = str(item_id or '')
        self.media_source_id = str(source or '')
        self._playback = uuid.uuid4().hex
        self._last_snapshot_media_title = ''
        b = self._binding
        if b:
            b.sample = b.operation = None
            b.held_playback = ''
            b.phase = 'loading'
            b.previous_drift = 0
            b.applied = 0
            b.loaded_rev = 0

    def _can_take_input(self, b, goal):
        # A new playback instance clears applied and loaded_rev until verified.
        return (not b.loading and not b.operation and b.phase == 'ready'
                and goal.hold in ('', 'buffering') and b.loaded_rev == goal.media_rev <= b.applied
                and goal.matches(self.item_id, self.media_source_id))

    def _is_clock_update(self, b, goal):
        previous = b.target
        return (previous is not None and previous.rev == b.applied and goal.rev == previous.rev + 1
                and b.pending_intent <= b.accepted and self._can_take_input(b, goal)
                and previous.origin is not None and previous.origin == goal.origin
                and not previous.paused and not goal.paused and previous.rate == goal.rate
                and previous.media_rev == goal.media_rev and _same(previous.item, goal.item)
                and bool(goal.source.strip()) and _same(previous.source, goal.source)
                and b.sample is not None and b.sample.state_known and not b.sample.paused and not b.sample.buffering)

    def _cache_toggle(self, b, goal, previous, s):
        # mpv exposes user pause separately from paused-for-cache. No position
        # or rate changes can be inferred from a cache transition.
        if not previous or s.paused == previous.paused:
            return None
        with self._writer:
            with self._lock:
                if not (previous.buffering or s.buffering or (goal.buffer_hold and b.awaiting_recovery_echo)):
                    return None
                if (not self._current(b) or b.target is not goal or (s.seq and s.seq < self._sample_seq)
                        or (b.sample is not previous and b.sample is not s)):
                    return False
                if (not self._can_take_input(b, goal) or (goal.rev != b.applied and not goal.buffer_hold)
                        or (s.paused and b.held_playback == self._playback)):
                    return None
                b.sample = s
                b.held_playback = ''
            sent = self._intent(b, 'pause' if s.paused else 'play', expected_goal=goal)
            if sent and previous.buffering != s.buffering:
                self._report(b)
            return sent

    def on_local_snapshot(self, snapshot, now=None):
        now = self._clock() if now is None else now
        with self._writer:
            with self._lock:
                b = self._binding
                if not b or not self._current(b) or b.loading:
                    return False
                s = self._sample(snapshot, now)
                if not s:
                    return False
                prev = b.sample
                b.sample = s
                goal = b.target
                if not goal:
                    if b.phase != 'ready':
                        self._dirty.set()
                    return False
                buffer_change = not prev or s.buffering != prev.buffering
                pending = goal.rev != b.applied or b.operation is not None
                if pending or buffer_change:
                    self._dirty.set()
                # An intermediate target cannot be applied until the latest
                # intent is acknowledged. The user can still adjust this file.
                continuing = ((b.pending_intent > b.accepted or (b.clock_update and s.state_known))
                              and not goal.hold and self._can_take_input(b, goal))
                # A user can toggle again before the local seek or its acknowledgement.
                drift_toggle = (goal.rev == b.applied and b.operation and
                                b.pending_intent > b.operation.start_seq and prev and prev.paused != s.paused)
            toggle = self._cache_toggle(b, goal, prev, s)
            if toggle is not None:
                return toggle
            if pending and not (continuing or drift_toggle or (buffer_change and goal.buffer_hold)):
                return False
            if buffer_change:
                return self._report(b)
            return self._local_change(b, goal, prev, s)

    def pump(self):
        """Drain one coalesced update on the existing command worker."""
        if not self._dirty.is_set() or not self._worker.acquire(blocking=False):
            return False
        try:
            with self._lock:
                self._dirty.clear()
                cleanup, self._cleanup = self._cleanup, None
                b = self._binding
            if cleanup:
                self._cleanup_player(cleanup)
            if not b:
                return True
            with self._lock:
                if not self._current(b) or b.failure:
                    return False
                goal = b.target
                playback = self._playback
                if goal and b.pending_intent > b.accepted:
                    return True
            if not goal:
                return self._bind(b)
            if not goal.matches(self.item_id, self.media_source_id):
                if b.primary or goal.media_rev <= b.loaded_rev:
                    return False
                if not self._load(b, goal):
                    return False
                playback = self._playback
            return self._settle(b, goal, playback)
        finally:
            self._worker.release()

    def _bind(self, b):
        raw = self._get_snapshot()
        with self._lock:
            if not self._current(b) or b.target:
                return False
            sample = self._sample(raw, self._clock())
            phase = 'ready' if sample and self.item_id else 'idle'
            changed = b.phase != phase or not b.sent
            b.sample, b.phase = sample, phase
            if sample:
                b.rate = sample.speed
        return self._report(b) if changed else True

    def _fail(self, b, goal, reason):
        with self._lock:
            if not self._current(b, goal):
                return False
            b.phase, b.failure = 'failed', reason
        self._report(b)
        return False

    def _load(self, b, goal):
        if not self._switch:
            return self._fail(b, goal, 'unsupported_media')
        with self._lock:
            if not self._current(b, goal):
                return False
            b.loading, b.phase = True, 'loading'
            b.operation = None
        self._report(b)
        try:
            loaded = self._switch(
                item_id=goal.item, media_source_id=goal.source,
                start_position_ms=goal.projected(self._clock(), b.offset), is_paused=goal.paused,
                valid=lambda: self._current(b), latest=lambda: self._current(b, goal))
        except Exception:
            loaded = False
        with self._lock:
            b.loading = False
            if not self._current(b):
                return False
            if loaded:
                # The native loader may already have applied the hold before
                # the first local sample of the new file.
                was_playing = b.held_playback == self._playback or (b.sample and not b.sample.paused)
                self._change_media(goal.item, loaded if isinstance(loaded, str) else goal.source)
                b.loaded_rev = goal.media_rev
                if was_playing and goal.hold and goal.intent == 'play':
                    b.held_playback = self._playback
            if b.target is not goal:
                self._dirty.set()
                return False
        return bool(loaded) or self._fail(b, goal, 'load_failed')

    def _settle(self, b, goal, playback):
        # A property write is not a confirmation. Probe after each write to
        # catch a media change before issuing a dependent command.
        s = self._read(b, goal)
        with self._lock:
            if not self._current(b, goal) or playback != self._playback:
                return False
            previous = b.sample
            stable = goal.rev == b.applied and not b.operation
            calibrating = (b.clock_update and goal.rev == b.applied + 1 and s and s.state_known
                           and self._can_take_input(b, goal))
            if s:
                if b.initial_rate is None:
                    b.initial_rate = s.speed
                b.rate = goal.rate
                b.loaded_rev = goal.media_rev
        if not s:
            if self._clock() - goal.received >= MAX_LOAD:
                return self._fail(b, goal, 'media_unavailable')
            return False
        toggle = self._cache_toggle(b, goal, previous, s)
        if toggle is not None:
            return toggle
        # The room hold pauses the healthy peer, not the player filling its cache.
        # Keep reporting until EWT has seen recovery, even on a delayed connection.
        if goal.buffer_hold and (s.buffering or b.awaiting_recovery_echo):
            return self._progress(b, goal, s, 'ready')
        if stable or calibrating:
            # A user action may have landed after the last poll but before
            # this clock update. Never steer back over that action.
            if self._local_change(b, goal, previous, s):
                return True
            if stable:
                return self._correct(b, goal, s)
            if not s.paused and not s.buffering and abs(s.ms - goal.projected(s.at, b.offset)) <= LANDING_MS:
                if not self._correct(b, goal, s):
                    return False
                with self._lock:
                    if not self._current_sample(b, goal, playback, s):
                        return False
                    b.applied = goal.rev
                return self._report(b)

        # Never replay a command while waiting for its property to settle.
        # A newer revision may supersede the goal, not the in-flight IPC.
        operations = ('seek', 'pause', 'speed')
        pending = b.operation
        if pending:
            observed = pending.observed(s, b.offset)
            if not observed and self._clock() >= pending.deadline:
                return self._fail(b, goal, pending.kind + '_timeout')
            if pending.goal is goal and goal.rev == b.applied:
                return self._observe_drift_seek(b, goal, playback, s, observed)
            if not observed:
                return self._progress(b, goal, s, 'seeking')
            b.operation = None
            if pending.goal is goal:
                operations = operations[operations.index(pending.kind) + 1:]

        for kind in operations:
            # A seek itself can start a cache wait before the next native write.
            if goal.buffer_hold and s.buffering:
                return self._progress(b, goal, s, 'ready')
            if kind == 'seek':
                value = goal.projected(self._clock(), b.offset)
                if abs(s.ms - value) < SEEK_TRIGGER_MS:
                    continue
            elif kind == 'pause':
                value = goal.paused
                if s.paused == value:
                    continue
            else:
                value = goal.rate
                if abs(s.speed - value) < .001:
                    continue
            if not self._write(b, goal, playback, s, kind, value):
                return False
            s = self._read(b, goal)
            if not s:
                return False
            with self._lock:
                if not self._current(b, goal) or playback != self._playback:
                    return False
                waiting = not b.operation.observed(s, b.offset)
                if not waiting:
                    b.operation = None
            if waiting:
                return self._progress(b, goal, s, 'seeking')
        with self._lock:
            if not self._current(b, goal) or playback != self._playback:
                return False
            b.sample, b.phase, b.applied = s, 'ready', goal.rev
            b.previous_drift = 0
        return self._report(b)

    def _observe_drift_seek(self, b, goal, playback, s, landed):
        # A seek on an already applied target only owns the position. It
        # started while playing, even if the reporter has since sampled pause.
        phase = 'ready' if landed else 'seeking'
        with self._writer:
            with self._lock:
                if not self._current_sample(b, goal, playback, s):
                    return False
                pause = s.paused and b.pending_intent <= b.operation.start_seq
                if landed:
                    b.operation = None
                if pause:
                    b.sample, b.phase = s, phase
                    b.held_playback = ''
            if pause:
                return self._intent(b, 'pause', expected_goal=goal)
            return self._progress(b, goal, s, phase)

    def _write(self, b, goal, playback, s, kind, value):
        with self._lock:
            if not self._current_sample(b, goal, playback, s):
                return False
            b.operation = _Operation(goal, kind, value, self._clock() + MAX_SEEK, b.seq)
        if kind == 'seek':
            ok = mpv_seek(self._player, value / 1000, exact=True)
        elif kind == 'pause':
            ok = mpv_set_pause(self._player, value)
            if ok:
                b.held_playback = playback if value and goal.intent == 'play' else ''
        else:
            return self._set_speed(b, goal, s, value)
        return ok or self._fail(b, goal, kind + '_failed')

    def _progress(self, b, goal, s, phase):
        with self._lock:
            if not self._current(b, goal):
                return False
            changed = b.phase != phase or not b.sample or b.sample.buffering != s.buffering
            b.sample, b.phase = s, phase
        return self._report(b) if changed else True

    def _set_speed(self, b, goal, s, rate):
        with self._lock:
            if not self._current(b, goal) or s.seq and s.seq < self._sample_seq:
                return False
            b.owned_rate = rate
        if not mpv_set_speed(self._player, rate):
            return self._fail(b, goal, 'rate_failed')
        return True

    def _local_change(self, b, goal, previous, s):
        action = s.change_from(previous, self._threshold)
        if not action or (action == 'setRate' and not b.primary):
            return False
        with self._writer:
            with self._lock:
                if self._binding is not b or b.target is not goal or (s.seq and s.seq < self._sample_seq):
                    return False
                b.sample = s
                fields = {}
                if action in ('play', 'pause'):
                    b.held_playback = ''
                if action == 'seek':
                    fields['positionMs'] = s.ms
                elif action == 'setRate':
                    b.rate = b.initial_rate = fields['baseRate'] = s.speed
                    b.owned_rate = None
            return self._intent(b, action, expected_goal=goal, **fields)

    def _correct(self, b, goal, s):
        drift = s.ms - goal.projected(s.at, b.offset)
        action, factor = compute_drift_correction(drift)
        if goal.paused or s.paused or b.primary or s.buffering:
            action, factor = 'none', 1.
        with self._lock:
            if not self._current(b, goal) or s.seq and s.seq < self._sample_seq:
                return False
            previous = b.previous_drift
            b.previous_drift = drift if action == 'seek' else 0
            b.sample = s
        rate = max(.25, min(4., round(goal.rate * factor, 4)))
        if abs(s.speed - rate) >= .001 and not self._set_speed(b, goal, s, rate):
            return False
        if action != 'seek' or previous * drift <= 0 or s.at - b.last_drift_seek < DRIFT_COOLDOWN:
            return True
        fresh = self._read(b, goal)
        if not fresh or fresh.buffering or self._local_change(b, goal, s, fresh):
            return False
        with self._lock:
            if not self._current(b, goal):
                return False
            b.last_drift_seek = s.at
            b.previous_drift = 0
            playback = self._playback
        if not self._write(b, goal, playback, fresh, 'seek', goal.projected(self._clock(), b.offset)):
            return False
        return self._progress(b, goal, fresh, 'seeking')
