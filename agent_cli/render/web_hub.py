"""EventHub — 웹 뷰어 연결 허브 (v10.115.0, ``WebRenderer`` 에서 분리).

허브가 가진 것: SSE 구독자 목록, 재접속 재생 버퍼(+누적 수), 이어받기 기록, 스티키 레지스트리,
뷰어 별명. 하는 일: 이벤트의 번호, 팬아웃, 새 연결의 스냅샷 조립, 연결 해제·종료.

번호와 이어받기 (F10): 이벤트는 허브의 락 안에서 — 보내는 그 자리에서 — 1 씩 느는 번호 ``seq`` 를 받는다. 보낸 순서가
곧 번호의 순서다(함께 도는 턴이 동시에 내도). 와이어에는 SSE ``id`` 로 ``<stream_epoch>:<seq>`` 가 나가고, 끊긴
클라이언트가 마지막 것을 돌려주면(커서) 그 뒤의 것만 보낸다. 이벤트는 셋으로 나뉜다:

- 영속 — 재생 버퍼에 남는다. 새로 온 사람도, 이어받는 사람도 받는다.
- 지나가는 것(압축 줄·상태 줄·띠를 걷으라는 신호 …) — 이어받기 기록에 남는다. 이어받는 사람만 받는다: 끊기지 않은
  화면이 그 사이 그린 것과 같아진다.
- 번호 없는 것 — 다음 값이 덮는 진행 틱과 스티키의 라이브 송출. 이어받을 때 스티키는 지금 값으로 늘 다시 간다.

스냅샷을 닫는 ``snapshot_end`` 는 제 번호가 없고 그때까지 방이 준 마지막 번호를 싣는다.

두 기록 모두 길이가 묶여 있다. 커서 뒤의 것이 이미 밀려났거나, 준 적 없는 번호이거나, 다른 프로세스의 것이면 이어 줄 수
없다 — ``replay_reset`` 과 함께 처음부터 보낸다(받는 쪽은 가진 것을 버리고 새로 그린다).

허브가 모르는 것: 이벤트의 모양(``task_id``·``note``·``hidx``·``ts`` 부착과
직렬화는 렌더러 ``_emit`` 이 한 번 해서 넘긴다), 스코프, 재생, ``status.json``.
뷰어 수가 바뀌면 생성 인자 ``on_viewers_changed`` 를 부를 뿐이고 — 렌더러가 거기에
``_publish_status`` 를 건다 — 스티키 변화가 status 를 뒤집는지도 렌더러 쪽 정책이다.

동시성: 허브 상태는 전부 허브의 ``_lock`` 하나 아래. 콜백과 센티널 put 은 락 밖
(콜백은 디스크 I/O 를 한다). 렌더러의 ``_lock`` 과 중첩해 잡는 자리는 없다.
"""

from __future__ import annotations

import heapq
import random
import secrets
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from queue import SimpleQueue
from typing import Any

from agent_cli.speaker_name import speaker_name

# Replay-buffer bound (persistent events). ~3-4 persistent events per turn →
# roughly a thousand turns of transcript; beyond that a reconnecting client
# gets a ``transcript_truncated`` notice + the most recent window. Live
# delivery is unaffected (connected clients received everything as it
# happened); only the mid-session reconnect replay is windowed. Full history
# survives on disk (history.jsonl → --resume replays from there).
_EVENT_BUFFER_MAX = 5000
# Bound of the catch-up log (the passing events a resumed client gets, see the
# module docstring). A cursor older than what either log still holds is answered
# with a full snapshot.
_CATCH_UP_MAX = 5000

# `EventHub.parse_cursor`: a cursor was given but it is not ours — garbage, or
# another process's. Not None ("no cursor"): that client has something on screen
# and must be told to drop it.
_CURSOR_FOREIGN = -1


class _JsonReady(dict):
    """A fan-out payload dict carrying its own serialized form.

    ``WebRenderer._emit`` serializes each event ONCE at the single fan-out
    point and caches the string here; the SSE generator (one per viewer) sends
    the cached string instead of re-``json.dumps``-ing the same dict per viewer
    per event — and buffer replay on reconnect reuses it too. Still a real
    dict, so tests and in-process consumers read fields normally.

    ``seq`` — the event's number (`EventHub.publish`), next to the body so the
    cached string stays valid. Unset on an event that carries none.
    """

    __slots__ = ("json_str", "seq")


# Fun default nicknames assigned to viewers on connect (browsers can't read
# the client's OS username, so a friendly auto-label is the practical
# identity). A random unused one is picked per connection.
_NICKNAMES = [
    "Sneaky Fox",
    "Witty Otter",
    "Brave Penguin",
    "Sleepy Panda",
    "Curious Cat",
    "Jazzy Llama",
    "Grumpy Walrus",
    "Dizzy Ferret",
    "Mellow Moose",
    "Snappy Crab",
    "Funky Gecko",
    "Loyal Hound",
    "Zesty Quokka",
    "Cosmic Yak",
    "Turbo Sloth",
    "Nifty Newt",
    "Rowdy Raccoon",
    "Bouncy Badger",
    "Spicy Mantis",
    "Chill Capybara",
]

# Sentinel event used by ``EventHub.unregister`` / ``shutdown_all`` to wake up
# the SSE generator's executor-thread queue wait. Pattern-matched in
# ``WebServer.stream_events`` as a stream-end signal — never serialised to a
# client.
_CLOSE_SENTINEL: tuple[str, dict] = ("__close__", {})


@dataclass
class WebConnection:
    """One active SSE subscriber. Server creates one per HTTP connection.

    ``viewer`` — the browser's own id (F8, kept in its ``localStorage`` and sent
    with the stream registration), "" when the client sent none. The person
    behind the connection is the viewer when there is one, else the connection
    itself (`EventHub.person_of`): two tabs of one browser are one person.

    ``readonly`` — a spectator (F11): receives the stream and nothing else."""

    id: str
    queue: SimpleQueue = field(default_factory=SimpleQueue)
    closed: threading.Event = field(default_factory=threading.Event)
    viewer: str = ""
    readonly: bool = False


#: Every spectator's name in the viewer list (F11) — not drawn from the pool, so
#: watching never uses up a name.
_SPECTATOR = "spectator"


class EventHub:
    """연결·재생 버퍼·스티키·별명을 가진 팬아웃 허브.

    Every connection is equal: all receive the fan-out AND may send input /
    queue messages (no controller/observer split) — except a spectator's
    (``WebConnection.readonly``), which only receives. ``_connections`` is
    append-order = oldest-first (snapshot fan-out).
    """

    def __init__(self, *, on_viewers_changed: Callable[[], None] | None = None) -> None:
        self._lock = threading.Lock()
        self._connections: list[WebConnection] = []
        # (event_name, data) — bounded deque; the oldest events fall off past
        # _EVENT_BUFFER_MAX (reconnect replay is windowed, disk history is
        # complete). _persistent_count keeps the TOTAL ever published so
        # register can report the gap.
        self._event_buffer: deque[tuple[str, dict[str, Any]]] = deque(
            maxlen=_EVENT_BUFFER_MAX
        )
        self._persistent_count = 0
        #: 이어받기 기록 — 지나가는 이벤트 (모듈 머리말)
        self._catch_up: deque[tuple[str, dict[str, Any]]] = deque(maxlen=_CATCH_UP_MAX)
        #: 마지막으로 준 번호
        self._seq = 0
        #: 두 기록에서 밀려난 가장 큰 번호 — 이보다 앞선 커서에는 이어 줄 수 없다
        self._gone = 0
        #: 이 허브의 번호 공간의 표식 — 다시 뜬 서버는 번호를 1 부터 다시 준다
        self.stream_epoch = secrets.token_urlsafe(8)
        # ── Sticky state registry ───────────────────────────────────
        # A "sticky" state is a single server value that is (a) broadcast live
        # to connected clients AND (b) replayed into each NEW connection's
        # snapshot — so a late / refreshed / second-browser client sees the
        # last value (plain SSE only reaches clients connected at emit time).
        # ``set_sticky`` does both; ``register`` walks this dict to rebuild the
        # snapshot. ``position``: ``ready`` (the top-bar must populate before
        # everything) and ``agent_roster`` (the names the buffered lines are
        # drawn with) go BEFORE the buffer, the rest append. Live only — the buffer
        # keeps history, the slot keeps "latest". NOT sticky: viewers
        # (connection-set-derived) / prompt snapshots (per-scope, on-demand).
        # name → {"event", "payload", "position"}.
        self._sticky: dict[str, dict[str, Any]] = {}
        # conn_id → fun nickname (assigned on register, shown to all viewers)
        self._nicknames: dict[str, str] = {}
        # viewer id → that browser's latest nickname. Kept after its connections
        # close (one entry per browser seen this session): work a person started
        # keeps their name while they reload, and a returning browser gets its
        # name back on register.
        self._viewer_names: dict[str, str] = {}
        #: The mark of this server process, sent in ``identity`` — the server sets
        #: it to `stream_epoch` in a parallel room. "" (a serial room): the event
        #: does not carry it. Every room's SSE ids do.
        self.epoch = ""
        #: The room is over (`shutdown_all`) — no stream opens any more.
        self.ended = False
        self._on_viewers_changed = on_viewers_changed

    # ─── 팬아웃 ───────────────────────────────────────────

    def _number_locked(self, event: str, data: _JsonReady, log: deque) -> None:
        """이벤트에 다음 번호를 주고 ``log`` 에 남긴다 — 팬아웃과 같은 락 안이라 번호·기록·보낸 순서가 하나다."""
        self._seq += 1
        data.seq = self._seq
        if len(log) == log.maxlen:
            self._gone = max(self._gone, log[0][1].seq)
        log.append((event, data))

    def _fan_out_locked(self, event: str, data: dict) -> None:
        for conn in self._connections:
            if not conn.closed.is_set():
                conn.queue.put((event, data))

    def publish(
        self, event: str, data: _JsonReady, *, persistent: bool, passing: bool = False
    ) -> None:
        """``(event, data)`` 를 열린 연결 전부의 큐에 넣고, ``persistent`` 면 재생
        버퍼에, 아니면 이어받기 기록에 쌓는다. ``data`` 는 호출자가 모양을 다 만들고
        직렬화까지 한 것. ``passing`` — 다음 값이 덮는 진행 틱: 번호도 기록도 없다."""
        with self._lock:
            if persistent:
                self._number_locked(event, data, self._event_buffer)
                self._persistent_count += 1
            elif not passing:
                self._number_locked(event, data, self._catch_up)
            self._fan_out_locked(event, data)

    def drop_buffered(self, predicate: Callable[[str, dict], bool]) -> int:
        """재생 버퍼에서 ``predicate(event, data)`` 가 참인 항목을 빼고 그 수를
        돌려준다. 누적 수도 같은 만큼 줄여 ``transcript_truncated`` 의 omitted 계산이
        어긋나지 않게 한다 (teammate kill 정리 — ``clear_agent_conversation``)."""
        with self._lock:
            kept: deque[tuple[str, dict[str, Any]]] = deque(
                maxlen=self._event_buffer.maxlen
            )
            removed = 0
            for event, data in self._event_buffer:
                if predicate(event, data):
                    removed += 1
                    continue
                kept.append((event, data))
            self._event_buffer = kept
            self._persistent_count -= removed
        return removed

    # ─── 스티키 ───────────────────────────────────────────

    def set_sticky(
        self,
        name: str,
        event: str,
        payload: dict[str, Any],
        *,
        live: _JsonReady,
        position: str = "append",
    ) -> None:
        """슬롯 ``name`` 을 ``(event, payload)`` 로 두고 ``live`` 를 라이브로 보낸다
        (비영속). 슬롯엔 날 ``payload`` 가 남아 새 연결의 스냅샷에 재생되고, 라이브
        쪽은 렌더러가 모양을 만든 ``live`` 다. ``position`` ('prepend' | 'append') 은
        스냅샷 안의 자리. 저장과 팬아웃은 한 락 아래서 한다."""
        with self._lock:
            self._sticky[name] = {
                "event": event,
                "payload": payload,
                "position": position,
            }
            self._fan_out_locked(event, live)

    def clear_sticky(self, name: str) -> None:
        """Drop a sticky slot so new connections no longer replay it — e.g.
        once a band is gone, a late/reconnecting client must NOT be handed
        the stale state."""
        with self._lock:
            self._sticky.pop(name, None)

    def sticky_payload(self, name: str) -> dict[str, Any] | None:
        """슬롯 ``name`` 의 payload (없으면 None)."""
        with self._lock:
            slot = self._sticky.get(name)
            return slot["payload"] if slot is not None else None

    def sticky_items(self, prefix: str = "") -> list[tuple[str, dict[str, Any]]]:
        """``prefix`` 로 시작하는 슬롯들의 ``(name, payload)`` — 락 아래 한 번에 뜬
        사본(슬롯 순서 = 처음 설정된 순서)."""
        with self._lock:
            return [
                (name, slot["payload"])
                for name, slot in self._sticky.items()
                if name.startswith(prefix)
            ]

    # ─── 연결 ─────────────────────────────────────────────

    def parse_cursor(self, raw: str | None) -> int | None:
        """A client's last SSE id (``<stream_epoch>:<seq>``, or a bare ``<seq>``
        for hand-driven use) → the number to resume after. ``None`` — no cursor
        (a first connect). ``_CURSOR_FOREIGN`` — one that is not ours."""
        text = (raw or "").strip()
        if not text:
            return None
        epoch, colon, number = text.rpartition(":")
        if colon and epoch != self.stream_epoch:
            return _CURSOR_FOREIGN
        try:
            return max(int(number), _CURSOR_FOREIGN)
        except ValueError:
            return _CURSOR_FOREIGN

    def register(
        self, conn: WebConnection, *, after: int | None = None
    ) -> list[tuple[str, dict]]:
        """Add ``conn`` as a subscriber. Every connection is equal — all may
        send input and queue messages (no controller/observer split).

        The returned snapshot starts with an ``identity`` event (so the client
        learns its ``conn_id`` before anything else — used for the viewer
        roster "(you)" mark and queued-message ownership), then the usual
        replay. Caller yields the snapshot, then loops on ``conn.queue`` for
        live events.

        ``after`` (`parse_cursor`) — the client reconnects and has everything up
        to that number: the replay is the numbered events past it (persistent and
        passing ones, in order) and ``identity`` says ``resumed``. When something
        past it is gone, or the number was never given here, the client gets the
        full replay instead, behind a ``replay_reset`` that tells it to drop what
        it has. Sticky state, ``identity`` and ``viewers`` come on every path:
        they are the values of now.
        """
        with self._lock:
            self._connections.append(conn)
            if self.ended:
                conn.closed.set()

            resumed = after is not None and self._gone <= after <= self._seq
            if resumed:
                logs = [
                    [entry for entry in log if entry[1].seq > after]
                    for log in (self._event_buffer, self._catch_up)
                ]
                snapshot = list(heapq.merge(*logs, key=lambda entry: entry[1].seq))
            else:
                snapshot = list(self._event_buffer)
                # Bounded buffer: when older events have been dropped, tell the
                # joining client HOW MANY are missing (rendered as a small notice
                # card) — the windowed replay must not read as the full story.
                omitted = self._persistent_count - len(snapshot)
                if omitted > 0:
                    snapshot.insert(0, ("transcript_truncated", {"omitted": omitted}))
            # Replay sticky state into the new connection's snapshot so a
            # late/refreshed/second-browser client sees the last value of each.
            # ``prepend`` slots (ready → top-bar, agent_roster → names) go ahead of the buffer;
            # ``append`` slots (worker_state/token_usage/queue) after.
            for slot in self._sticky.values():
                entry = (slot["event"], slot["payload"])
                if slot["position"] == "prepend":
                    snapshot.insert(0, entry)
                else:
                    snapshot.append(entry)
            # ``identity`` first: the client needs its conn_id before anything.
            identity = {"conn_id": conn.id}
            if self.epoch:
                identity["epoch"] = self.epoch
            if resumed:
                identity["resumed"] = True
            elif after is not None:
                snapshot.insert(0, ("replay_reset", {"reason": "cursor unavailable"}))
            snapshot.insert(0, ("identity", identity))
            self._assign_nickname_locked(conn)
            # Live viewers: the JOINING conn learns the roster via its snapshot
            # (no extra queue event — keeps single-conn queue assertions
            # clean); EXISTING conns learn via their queue.
            payload = self._viewers_payload_locked()
            snapshot.append(("viewers", payload))
            for c in self._connections:
                if c is not conn and not c.closed.is_set():
                    c.queue.put(("viewers", payload))
            # 스냅샷의 끝 (v10.8.1): 클라이언트는 여기까지 타임라인을 숨긴 채 재생하고
            # 한 번에 맨 아래로 점프한 뒤 보여 준다 — 열 때마다 카드가 쌓이며
            # 내려가는 스크롤이 보이지 않는다. 그 다음부터는 라이브 이벤트다.
            # 번호는 방이 준 마지막 것 — 여기까지 받은 사람의 커서다: 빈 방에 붙은 사람도 커서를 갖고, 새로 온 사람에게 오기
            # 전의 지나간 이벤트가 이어받을 때 가지 않는다.
            end = _JsonReady(events=len(snapshot))
            end.seq = self._seq
            snapshot.append(("snapshot_end", end))
        self._viewers_changed()  # 락 밖: 렌더러 콜백은 디스크 I/O 를 한다
        return snapshot

    def unregister(self, conn: WebConnection) -> None:
        """Drop ``conn`` and wake any pending queue waiter.

        The sentinel put is the symmetric pair of ``register``'s list append:
        register exposes the queue to writers, unregister signals readers to
        stop (else the SSE generator's ``queue.get(timeout=15)`` leaks its
        executor thread for up to 15s after disconnect).
        """
        with self._lock:
            if conn in self._connections:
                self._connections.remove(conn)
            self._nicknames.pop(conn.id, None)
            # the leaver is already removed → broadcast the decremented count
            self._broadcast_viewers_locked()
        self._viewers_changed()  # 락 밖: 렌더러 콜백은 디스크 I/O 를 한다
        conn.queue.put(_CLOSE_SENTINEL)

    def shutdown_all(self) -> None:
        """Close every active SSE generator (used on shutdown).

        Pushes the ``__close__`` sentinel into each connection's queue so the
        SSE generator's blocking executor-thread ``queue.get`` wakes up and
        breaks out of its loop. Idempotent — second call finds an empty
        connection list and no-ops.

        Called from three places: the FastAPI ``shutdown`` lifespan hook
        (uvicorn's own SIGINT path), ``main.py``'s ``finally`` block
        (belt-and-braces) — either ordering leaves the worker thread free to
        finalise the session — and the idle exit, where uvicorn would wait for
        the spectators' open streams first. A connection that comes after it
        gets its snapshot and is closed (`ended`).
        """
        with self._lock:
            self.ended = True
            for conn in self._connections:
                if not conn.closed.is_set():
                    conn.closed.set()
                    conn.queue.put(_CLOSE_SENTINEL)
            self._connections.clear()

    def _viewers_changed(self) -> None:
        if self._on_viewers_changed is not None:
            self._on_viewers_changed()

    # ─── 별명·뷰어 ────────────────────────────────────────

    def _assign_nickname_locked(self, conn: WebConnection) -> None:
        """An assigned name is never one another open person holds (F8). A
        returning browser (a known ``viewer``) gets its name back unless
        someone else holds it now — then a fresh draw, which becomes its
        remembered name. Another tab of a person already here takes that
        person's name as it is. The draw takes, in order: a pool name nobody
        holds and no browser of this session is remembered by; else a pool
        name nobody holds (an absent browser's remembered name may go); else
        ``<pool name> #<k>`` with ``k`` counted up past the names held. A name a
        person chooses (`set_nickname`) is theirs even if it is taken. A
        spectator is just that."""
        if conn.readonly:
            self._nicknames[conn.id] = _SPECTATOR
            return
        held = set(self._nicknames.values())
        name = self._viewer_names.get(conn.viewer) if conn.viewer else None
        here = any(c is not conn and c.viewer == conn.viewer for c in self._connections)
        if not name or (name in held and not here):
            remembered = set(self._viewer_names.values())
            free = [n for n in _NICKNAMES if n not in held and n not in remembered]
            free = free or [n for n in _NICKNAMES if n not in held]
            if free:
                name = random.choice(free)
            else:  # more people than pool — disambiguate with a counter
                base, k = random.choice(_NICKNAMES), len(self._nicknames) + 1
                while f"{base} #{k}" in held:
                    k += 1
                name = f"{base} #{k}"
        self._nicknames[conn.id] = name
        if conn.viewer:
            self._viewer_names[conn.viewer] = name

    def _viewers_payload_locked(self) -> dict:
        """`{count, viewers:[{id, name, readonly?}]}` for the open connections
        (``readonly`` on a spectator's only). The client matches its own
        ``conn_id`` to mark "(you)"."""
        vs = [
            {"id": c.id, "name": self._nicknames.get(c.id, "?")}
            | ({"readonly": True} if c.readonly else {})
            for c in self._connections
            if not c.closed.is_set()
        ]
        return {"count": len(vs), "viewers": vs}

    def _broadcast_viewers_locked(self) -> None:
        """Push the current viewer roster to every remaining client's queue.
        Caller must hold ``self._lock``."""
        payload = self._viewers_payload_locked()
        for c in self._connections:
            if not c.closed.is_set():
                c.queue.put(("viewers", payload))

    def nickname_for(self, conn_id: str | None) -> str:
        """The fun nickname assigned to ``conn_id`` (for queued-message
        attribution), or "?" if unknown."""
        with self._lock:
            return self._nicknames.get(conn_id or "", "?")

    def set_nickname(
        self, conn_id: str | None, name: str, *, back_from: list | None = None
    ) -> bool:
        """Let a viewer rename itself (the fun default is pre-filled in the
        UI, the user edits/confirms). Cleaned (``speaker_name``), trimmed and
        length-capped; empty rejected.
        Rebroadcasts the roster so everyone sees the new name.

        The name belongs to the person (F8): a connection with a ``viewer``
        renames every open connection of that viewer (two tabs, one name) and
        the name remembered for it; one without renames just itself.

        ``back_from`` — not a choice: a page that was cut off asks for the name
        it had been *assigned*. It gets it only while no other open person holds
        it, as in `_assign_nickname_locked`; a newcomer may have drawn it in the
        meantime. The ids are the page's own earlier connections: one the server
        has not yet seen close is not another person."""
        name = speaker_name(name or "").strip()[:24]
        if not conn_id or not name:
            return False
        with self._lock:
            if back_from is not None:
                held = {c.id: self._nicknames.get(c.id) for c in self._connections}
                if held.pop(conn_id, None) is None or any(
                    n == name and c not in back_from for c, n in held.items()
                ):
                    return False
            self._nicknames[conn_id] = name
            viewer = self._viewer_of_locked(conn_id)
            if viewer:
                self._viewer_names[viewer] = name
                for c in self._connections:
                    if c.viewer == viewer and not c.closed.is_set():
                        self._nicknames[c.id] = name
            self._broadcast_viewers_locked()
        return True

    def note_viewer(self, viewer: str) -> None:
        """A person known by ``viewer`` spoke without a stream of theirs being
        open (`/api/input`'s ``viewer`` — a reload race, an API caller). Remember
        the id so the screen can label them (`person_label`); a browser seen
        before keeps its name."""
        with self._lock:
            self._viewer_names.setdefault(viewer, "")

    def _viewer_of_locked(self, conn_id: str) -> str:
        """The open connection ``conn_id``'s viewer id ("" when it sent none or
        is not open). Caller holds ``self._lock``."""
        for c in self._connections:
            if c.id == conn_id and not c.closed.is_set():
                return c.viewer
        return ""

    def person_of(self, conn_id: str) -> str:
        """The person behind ``conn_id`` (F8) — the viewer id the open
        connection registered with, else ``conn_id`` itself (an old client, an
        API caller, a connection that already closed)."""
        with self._lock:
            return self._viewer_of_locked(conn_id) or conn_id

    def person_name(self, person: str) -> str:
        """A person's (`person_of`) nickname — the browser's latest one for a
        viewer id (also after it disconnected), the connection's for a
        connection id, "?" if unknown or nameless. This is the name their
        words carry (the model reads it as the author)."""
        with self._lock:
            return self._viewer_names.get(person) or self._nicknames.get(person, "?")

    def person_label(self, person: str) -> str:
        """The name the SCREEN shows for a person — `person_name`, except that
        a viewer known only by id (`note_viewer` — it never opened a stream
        here, e.g. an API caller) is "someone". Human-only: never the author
        the model reads."""
        with self._lock:
            if person in self._viewer_names:
                return self._viewer_names[person] or "someone"
            return self._nicknames.get(person, "?")

    def viewer_count(self) -> int:
        """Number of live (not-closed) browser subscribers, spectators
        included. Exposed via /api/health so
        a front controller (e.g. a board) can tell 'someone is watching' from
        'nobody here' before disrupting the session."""
        with self._lock:
            return sum(1 for c in self._connections if not c.closed.is_set())

    def has_live_connections(self) -> bool:
        """Whether at least one browser that takes part is still subscribed (not
        closed). The idle-reaper's primary 'someone is here' signal — a
        spectator does not keep the room open."""
        with self._lock:
            return any(
                not c.closed.is_set() and not c.readonly for c in self._connections
            )

    # ─── 테스트용 읽기 ────────────────────────────────────

    @property
    def events(self) -> deque[tuple[str, dict[str, Any]]]:
        """재생 버퍼 그대로 (``(event, data)`` 의 deque)."""
        return self._event_buffer

    @property
    def persistent_count(self) -> int:
        """지금까지 publish 된 영속 이벤트의 누적 수 (버퍼에서 밀려난 것 포함)."""
        with self._lock:
            return self._persistent_count

    @property
    def connections(self) -> list[WebConnection]:
        """등록된 연결 목록의 사본."""
        with self._lock:
            return list(self._connections)
