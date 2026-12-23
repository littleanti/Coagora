"""병렬 턴을 다루는 서버 쪽 (F8) — 턴 목록·턴 하나의 정지와 멈춘 사람·"Stop everything" 의 조용함·사람의 정체·
📋 띠의 기다리는 회신·레코드보다 먼저 그린 카드의 서수·연 턴 수·이벤트의 턴·턴의 띠·잡 칩의 이름표.

고정하는 것:

- ``GET /api/turns`` 는 열린 턴 ``{id, owner, label, opened_by}`` 와 턴을 기다리는 소유자 ``{owner, label}`` — 글은
  싣지 않는다. ``POST /api/turn/{id}/stop`` 은 그 턴의 플래그만 세운다(방·다른 턴·에이전트는 그대로). 모르는·닫힌
  턴은 404, 직렬 세션은 둘 다 409, 토큰이 없으면 401. 보는 이는 모두 같다 — 누구의 턴이든 멈추되 누구인지 대야 한다
  (없으면 400).
- 먼저 누른 사람의 이름이 멈춘 턴의 ``scope_end`` 에 남는다(``stopped_by`` — 재접속 버퍼와 재개의 사이드카에 함께).
  정지가 닿기 전에 스스로 끝난 턴에는 없다. ``/api/stop`` 의 ``main`` 은 병렬 방에서 누른 사람의 턴만, ``all`` 은 모두를
  멈추고 누가 눌렀는지 방에 알린다.
- "Stop everything" 의 조용함은 그것이 세운 플래그(`AgentRegistry.quiet_stops`)의 것이다 — 그때 멈춘 턴은 늦게 정리해도
  조용하고, 그 뒤에 열린 다른 사람의 턴은 그것을 되살리지 않는다. 턴 하나의 정지는 조용하지 않다.
- 사람은 브라우저의 viewer id 다(없으면 접속 id) — 다시 붙어도 같은 사람이고 그 사람 앞의 일(보고)이 그 사람의 턴에
  간다. 예약된 id(``system``·주소·항목 id 꼴)는 400.
- 닫힌 턴이 기다리던 회신은 회신이 올 때까지 📋 띠에 남는다 — 그 사람의 다음 턴도 그것을 싣는다(모델의 꼬리는 턴마다).
- 병렬 턴의 레코드보다 먼저 그린 카드는 그 턴의 다음 레코드의 서수에 묶인다(``card_hidx``) — 다른 턴의 레코드가
  사이에 들어도. 직렬은 종전대로 ``hidx`` 를 곧바로 싣는다.
- ``worker_state.opened_turns`` 는 늘기만 한다. 병렬 턴 안의 이벤트는 ``turn_id`` 를 싣고 직렬에는 없다. 🔁·⏳ 띠는
  턴마다다. 사람의 잡 칩은 ``owner_label`` 을 싣는다.

순서는 사건(Event·Barrier)으로 쥔다 — 잠을 자며 기다리지 않는다(`_until` 은 시한 있는 조건 기다림).
"""

from __future__ import annotations

import random
import threading
import weakref
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from starlette.testclient import TestClient

import agent_cli.pump as pump_mod
import agent_cli.render.web_hub as web_hub_mod
from agent_cli import item_ids, session_slots
from agent_cli.context.manager import ContextManager
from agent_cli.instance_file import read_status_file
from agent_cli.loop.ledger import Ledger
from agent_cli.main_input import MAIN, MainInput, person_id_refusal
from agent_cli.post import envelope
from agent_cli.post.office import SYSTEM, PostOffice
from agent_cli.render import get_renderer, set_renderer
from agent_cli.render.web import WebRenderer
from agent_cli.render.web_hub import WebConnection
from agent_cli.subagent import agent_stop
from agent_cli.subagent.agent_stop import LinkedStop
from agent_cli.subagent.agents_live import AgentRegistry
from agent_cli.tools.result import ToolResult
from agent_cli.turns import Turn, TurnRegistry
from agent_cli.web.server import SERIAL_HAS_NO_TURNS, WebServer, create_app
from agent_cli.web.slash import WebDispatchOutput
from agent_cli.web.surface import WebSurface
from tests.pump_support import FakeSurface
from tests.test_agents_live import make_registry
from tests.test_parallel_pump import _actor, _pumping, _Registry, _until
from tests.test_turn_slots import _Turn
from tests.test_wake_queries_table import _workerless
from tests.test_web_parallel_turns import (
    _BOUND,
    _boot,
    _held_until,
    _held_until_stopped,
)

TOKEN = "testtoken"


@pytest.fixture(autouse=True)
def _keep_renderer():
    """전역 렌더러를 거는 테스트가 있다 — 테스트 뒤 되돌린다."""
    before = get_renderer()
    yield
    set_renderer(before)


def _client(server: WebServer) -> TestClient:
    return TestClient(create_app(server), base_url="http://localhost")


def _parallel(max_concurrent: int = 2):
    """병렬 세션의 서버 — main 상자가 턴으로 열린다(`TurnRegistry`)."""
    server = WebServer(WebRenderer(), token=TOKEN)
    turns = TurnRegistry(server.main_input.post, MAIN, max_concurrent=max_concurrent)
    return server, turns


def _open(server: WebServer, turns: TurnRegistry, room: threading.Event | None = None):
    """줄 선 말 하나로 턴을 열고 표면처럼 서버에 건다 — ``(턴, 그 턴의 정지)``."""
    turn, opened = server.main_input.wait_to_open_turn(turns, timeout=0)
    stop = LinkedStop(room, lambda: False)
    server.add_turn(turn, opened_by=opened["message"]["id"], stop=stop)
    return turn, stop


# ── 턴 목록·턴 하나의 정지 (연구 브랜치 TestPerTurnInterrupt 의 이식) ─────────


class TestTurnEndpoints:
    def test_a_serial_session_says_so_instead_of_an_empty_list(self):
        """빈 목록은 "지금 아무것도 돌지 않는다" 와 가르지 못한다 — 직렬은 409."""
        server = WebServer(WebRenderer(), token=TOKEN)
        client = _client(server)
        r = client.get(f"/api/turns?token={TOKEN}")
        assert r.status_code == 409 and r.json()["detail"] == SERIAL_HAS_NO_TURNS
        r = client.post(f"/api/turn/t-1/stop?token={TOKEN}")
        assert r.status_code == 409 and r.json()["detail"] == SERIAL_HAS_NO_TURNS
        assert server.turns_view() is None and server.parallel_turns is False

    def test_lists_open_turns_and_waiting_owners_without_their_words(self):
        server, turns = _parallel(max_concurrent=2)
        hub = server.renderer.hub
        for conn, name in (("conn-a", "ann"), ("conn-b", "bob"), ("conn-c", "cat")):
            hub.set_nickname(conn, name)
        said_a = server.enqueue("conn-a", "SECRET-A")
        said_b = server.enqueue("conn-b", "SECRET-B")
        a, _ = _open(server, turns)
        b, _ = _open(server, turns)
        server.enqueue("conn-c", "SECRET-C")  # 상한이 찼다 — 자리를 기다린다
        server.main_input.post.deliver(envelope.system("m-9", "schedule", MAIN, "tick"))
        r = _client(server).get(f"/api/turns?token={TOKEN}")
        assert r.status_code == 200
        body = r.json()
        assert body["turns"] == [
            {
                "id": turn.id,
                "owner": owner,
                "label": label,
                "lane": lane,
                "opened_by": said["id"],
            }
            for turn, owner, label, lane, said in (
                (a, "conn-a", "ann", 0, said_a),
                (b, "conn-b", "bob", 1, said_b),
            )
        ]
        assert body["waiting"] == [
            {"owner": "conn-c", "label": "cat", "lane": 2},
            {"owner": SYSTEM, "label": "system"},
        ]
        assert "SECRET" not in r.text and "tick" not in r.text

    def test_a_turn_opened_by_mail_says_mail(self):
        server, turns = _parallel()
        server.main_input.post.deliver(envelope.system("m-1", "job", MAIN, "done"))
        turn, _opened = server.main_input.wait_to_open_turn(turns, timeout=0)
        surface = WebSurface(
            renderer=server.renderer,
            server=server,
            ctx=None,
            binding=None,
            dispatch=lambda *a: False,
        )
        surface.turn_began(turn, {"mail": {}}, threading.Event())
        try:
            (listed,) = server.turns_view()["turns"]
            assert listed == {
                "id": turn.id,
                "owner": SYSTEM,
                "label": "system",
                "opened_by": "mail",
            }
        finally:
            surface.turn_ended(turn)
        assert server.turns_view()["turns"] == []  # 끝난 턴은 목록에서 빠진다

    def test_stops_only_the_named_turn(self):
        """그 턴만의 플래그 — 방의 플래그·다른 턴·에이전트는 그대로다."""
        server, turns = _parallel()
        server.agent_registry = registry = MagicMock()
        room = threading.Event()
        server.set_stop_handle(room)
        server.enqueue("conn-a", "A")
        server.enqueue("conn-b", "B")
        a, a_stop = _open(server, turns, room)
        b, b_stop = _open(server, turns, room)
        r = _stop(server, a.id, conn_id="conn-b")  # 남의 턴도 멈춘다
        assert r.status_code == 200 and r.json() == {"stopped": True, "turn": a.id}
        assert a_stop.is_set() and not b_stop.is_set() and not room.is_set()
        assert registry.method_calls == []  # 에이전트를 멈추지 않았다
        assert registry.quiet_stops.add.call_count == 0  # 조용한 정지가 아니다
        assert {t["id"] for t in server.turns_view()["turns"]} == {a.id, b.id}

    @pytest.mark.parametrize("closed", [False, True], ids=["unknown", "closed"])
    def test_an_unknown_or_closed_turn_is_404(self, closed):
        server, turns = _parallel()
        tid = "t-999"
        if closed:
            server.enqueue("conn-a", "A")
            turn, stop = _open(server, turns)
            server.remove_turn(turn.id)
            server.remove_turn(turn.id)  # 멱등
            tid = turn.id
        r = _stop(server, tid, conn_id="conn-a")
        assert r.status_code == 404 and r.json()["detail"] == "no such open turn"
        if closed:
            assert not stop.is_set()

    @pytest.mark.parametrize(
        ("who", "detail"),
        [
            ({}, "say who is stopping it"),
            ({"conn_id": "", "viewer": ""}, "say who is stopping it"),
            ({"conn_id": "system"}, "conn_id "),
            ({"viewer": "t-1"}, "viewer "),
        ],
    )
    def test_a_stop_names_who_pressed_it(self, who, detail):
        server, turns = _parallel()
        server.enqueue("conn-a", "A")
        turn, stop = _open(server, turns)
        r = _stop(server, turn.id, **who)
        assert r.status_code == 400 and r.json()["detail"].startswith(detail)
        assert not stop.is_set()

    def test_requires_the_token(self):
        server, _turns = _parallel()
        client = _client(server)
        assert client.get("/api/turns?token=wrong").status_code == 401
        assert client.post("/api/turn/t-1/stop?token=wrong").status_code == 401


def _stop(server: WebServer, turn_id: str, **who):
    """``who``(``conn_id``·``viewer``)가 턴 하나의 정지를 누른다."""
    return _client(server).post(f"/api/turn/{turn_id}/stop?token={TOKEN}", json=who)


def _stop_room(server: WebServer, scope: str, **who):
    return _client(server).post(
        f"/api/stop?token={TOKEN}", json={"scope": scope, **who}
    )


class TestWhoStoppedATurn:
    """멈춘 사람 — 먼저 누른 사람이 남고, 정지가 일을 끊은 턴에만 적힌다."""

    @staticmethod
    def _named(server: WebServer, conn_id: str, name: str, viewer: str = "") -> None:
        server.renderer.hub.register(WebConnection(id=conn_id, viewer=viewer))
        server.renderer.hub.set_nickname(conn_id, name)

    def _room(self, *people: str):
        """이름 붙은 사람들이 턴을 하나씩 연 방 — ``(server, turns, 방의 정지, {사람: (턴, 정지)})``."""
        server, turns = _parallel(max_concurrent=len(people))
        room = threading.Event()
        server.set_stop_handle(room)
        opened = {}
        for name in people:
            self._named(server, f"conn-{name}", name)
            server.enqueue(f"conn-{name}", f"{name} asks")
            opened[name] = _open(server, turns, room)
        return server, turns, room, opened

    @staticmethod
    def _stopped_by(server: WebServer) -> dict:
        return {t["label"]: t.get("stopped_by") for t in server.turns_view()["turns"]}

    def test_the_first_presser_counts(self):
        server, _turns, _room, opened = self._room("ann", "bob")
        watcher = WebConnection(id="w")
        server.renderer.hub.register(watcher)
        _drain(watcher)
        a, a_stop = opened["ann"]
        for name in ("bob", "ann"):
            assert _stop(server, a.id, conn_id=f"conn-{name}").status_code == 200
        assert a_stop.is_set()
        assert self._stopped_by(server) == {"ann": "bob", "bob": None}
        told = [d for e, d in _drain(watcher) if e == "turn_stopping"]
        assert [(d["turn_id"], d["by"]) for d in told] == [(a.id, "bob")]
        assert server.remove_turn(a.id) == "bob"
        assert server.remove_turn(a.id) == ""  # 멱등

    def test_a_turn_that_was_already_stopping_is_not_the_later_pressers(self):
        """누르지 않은 정지(🔁 확인의 Stop — 엔진이 플래그를 세운다) 뒤에 누른 사람은 멈춘 사람이 아니다."""
        server, _turns, _room, opened = self._room("ann")
        a, a_stop = opened["ann"]
        a_stop.set()
        assert _stop(server, a.id, conn_id="conn-ann").status_code == 200
        assert self._stopped_by(server) == {"ann": None}

    @pytest.mark.parametrize(
        ("who", "shown"),
        [
            ({"conn_id": "conn-gone"}, "someone"),  # 끊긴 접속 — 이름을 모른다
            ({"viewer": "bench-1"}, "bench-1"),  # 이름 없이 id 로만 아는 호출자
        ],
    )
    def test_a_presser_without_a_name(self, who, shown):
        server, _turns, _room, opened = self._room("ann")
        assert _stop(server, opened["ann"][0].id, **who).status_code == 200
        assert self._stopped_by(server) == {"ann": shown}

    def test_the_main_stop_is_the_callers_own_turn(self):
        server, turns, room, opened = self._room("ann", "bob")
        self._named(server, "tab-1", "cat", viewer="v1")
        self._named(server, "tab-2", "cat", viewer="v1")
        r = _stop_room(server, "main", conn_id="conn-ann")
        assert r.json() == {"stopped": True, "agents": []}
        assert opened["ann"][1].is_set() and not opened["bob"][1].is_set()
        assert not room.is_set()
        assert self._stopped_by(server) == {"ann": "ann", "bob": None}
        # 열린 턴이 없는 사람 — 남의 턴을 대신 멈추지 않는다
        r = _stop_room(server, "main", conn_id="tab-2", viewer="v1")
        assert r.json() == {"stopped": False, "agents": []}
        # 같은 사람의 다른 탭은 그 사람이다
        turns.close(opened["bob"][0].id)
        server.remove_turn(opened["bob"][0].id)
        server.enqueue("tab-1", "cat asks")
        _cat, cat_stop = _open(server, turns, room)
        assert _stop_room(server, "main", conn_id="tab-2").json()["stopped"] is True
        assert cat_stop.is_set()
        # 누구인지 모르면 누구의 턴인지도 모른다
        r = _stop_room(server, "main")
        assert r.status_code == 400
        assert r.json()["detail"].startswith("say who is stopping it")

    def test_stop_everything_marks_every_running_turn_and_tells_the_room(self):
        server, turns, room, opened = self._room("ann", "bob")
        server.agent_registry = SimpleNamespace(
            quiet_stops=weakref.WeakSet(), stop_all_runs=lambda **kw: []
        )
        _stop(server, opened["ann"][0].id, conn_id="conn-ann")  # 먼저 스스로 멈췄다
        watcher = WebConnection(id="w")
        server.renderer.hub.register(watcher)
        _drain(watcher)
        r = _stop_room(server, "all", conn_id="conn-bob")
        assert r.json() == {"stopped": True, "agents": []}
        assert room.is_set() and room in server.agent_registry.quiet_stops
        assert self._stopped_by(server) == {"ann": "ann", "bob": "bob"}
        sent = _drain(watcher)
        assert [d["turn_id"] for e, d in sent if e == "turn_stopping"] == [
            opened["bob"][0].id
        ]
        # 순간의 알림이다 — 늦게 온 화면은 목록의 ``stopped_by`` 로 안다
        late = server.renderer.hub.register(WebConnection(id="late"))
        assert "turn_stopping" not in [e for e, _ in late]
        (line,) = [d for e, d in sent if e == "turn_error"]
        assert line["failed"] is False  # 오류가 아니라 중립 줄이다
        assert line["content"] == (
            "\u2068bob\u2069 pressed Stop everything — stopping everyone's turns and all agents' "
            "current runs"
        )
        # 누르기 전에 열렸지만 아직 걸리지 않았던 턴도 그 사람이 멈춘 것이다
        for turn, _s in opened.values():
            turns.close(turn.id)
            server.remove_turn(turn.id)
        server.enqueue("conn-ann", "ann again")
        _open(server, turns, room)
        assert self._stopped_by(server) == {"ann": "bob"}
        # 다시 눌러도 먼저 누른 사람이다
        _stop_room(server, "all", conn_id="conn-ann")
        server.enqueue("conn-bob", "bob again")
        _open(server, turns, room)
        assert self._stopped_by(server) == {"ann": "bob", "bob": "bob"}

    def test_a_new_room_flag_forgets_who_set_the_old_one(self):
        server, turns, _room, opened = self._room("ann")
        server.trigger_stop(by="ann")
        fresh = threading.Event()
        server.set_stop_handle(fresh)
        fresh.set()  # 사람이 누르지 않은 정지 (Ctrl+C)
        turns.close(opened["ann"][0].id)
        server.remove_turn(opened["ann"][0].id)
        server.enqueue("conn-ann", "ann again")
        _open(server, turns, fresh)
        assert self._stopped_by(server) == {"ann": None}

    def test_a_turn_that_registers_late_still_knows_who_stopped_it(self):
        """턴의 스레드가 떴지만 아직 걸리지 않은 사이 "Stop everything" 이 서고, 방이 다음 턴에게 새 플래그까지 건 뒤에야
        걸려도 — 그 턴을 멈춘 것은 옛 플래그이고, 누른 사람의 이름이 남는다."""
        server, turns, room, bob = self._room("bob", "cat")
        turns.close(bob["cat"][0].id)
        server.remove_turn(bob["cat"][0].id)
        self._named(server, "conn-ann", "ann")
        server.enqueue("conn-ann", "ann asks")
        late, opened = server.main_input.wait_to_open_turn(turns, timeout=0)
        server.trigger_stop(by="bob")
        server.set_stop_handle(threading.Event())
        server.add_turn(
            late, opened_by=opened["message"]["id"], stop=LinkedStop(room, bool)
        )
        assert self._stopped_by(server) == {"bob": "bob", "ann": "bob"}

    def test_stop_everything_needs_no_name_and_says_nothing_when_idle(self):
        server, _turns, _room, _opened = self._room("ann")
        seen = []
        server.renderer.error = lambda text, turn, **kw: seen.append(text)
        assert _stop_room(server, "all").json()["stopped"] is True
        assert seen[0].startswith("\u2068someone\u2069 pressed Stop everything")
        server.set_stop_handle(None)
        assert _stop_room(server, "all").json() == {"stopped": False, "agents": []}
        assert len(seen) == 1
        # 도는 턴 없이 에이전트만 멈췄어도 방은 누가 눌렀는지 본다 — 에이전트만의 정지는 이름을 묻지 않고 적지도 않는다
        server.agent_registry = SimpleNamespace(
            quiet_stops=weakref.WeakSet(), stop_all_runs=lambda **kw: ["agt-1"]
        )
        stopped = {"stopped": False, "agents": ["agt-1"]}
        assert _stop_room(server, "agents").json() == stopped and len(seen) == 1
        assert _stop_room(server, "all", conn_id="conn-ann").json() == stopped
        assert seen[1].startswith("\u2068ann\u2069 pressed Stop everything")

    def test_a_serial_room_is_as_before(self):
        """직렬 방의 정지는 누구인지 묻지 않고, 아무것도 더 알리지 않는다."""
        server = WebServer(WebRenderer(), token=TOKEN)
        watcher = WebConnection(id="w")
        server.renderer.hub.register(watcher)
        _drain(watcher)
        for scope in ("main", "all"):
            handle = threading.Event()
            server.set_stop_handle(handle)
            r = _stop_room(server, scope, conn_id="w", viewer="v1")
            assert r.json() == {"stopped": True, "agents": []} and handle.is_set()
        assert _drain(watcher) == []


class TestTheRoomsEpoch:
    """``identity`` 의 ``epoch`` — 서버 프로세스의 표식(SSE ``id`` 에 실리는 것과 같다). 화면은 읽지 않는다: 이어받았는지는
    ``resumed`` 로 안다(`sse.js`)."""

    @staticmethod
    def _identity(server: WebServer, conn: str) -> dict:
        event, payload = server.renderer.hub.register(WebConnection(id=conn))[0]
        assert event == "identity"
        return payload

    def test_every_parallel_server_has_its_own(self):
        here, there = (
            WebServer(WebRenderer(), token=TOKEN, parallel=True) for _ in range(2)
        )
        first, again = self._identity(here, "a"), self._identity(here, "b")
        assert first["epoch"] and first["epoch"] == again["epoch"]
        assert self._identity(there, "a")["epoch"] != first["epoch"]

    def test_a_serial_room_has_none(self):
        server = WebServer(WebRenderer(), token=TOKEN)
        assert self._identity(server, "a") == {"conn_id": "a"}


class TestAPersonsLane:
    """``lane`` — 사람마다 번호 하나. 화면은 그것으로 같은 사람의 턴을 같은 색으로 묶는다."""

    def test_the_list_gives_each_person_a_number_that_a_rename_keeps(self):
        server, turns = _parallel(1)
        hub = server.renderer.hub
        for conn in ("conn-a", "conn-b"):
            hub.register(WebConnection(id=conn))
            hub.set_nickname(conn, "kim")  # 두 사람의 이름이 같다
            server.enqueue(conn, "hi")
        _open(server, turns)

        def lanes():
            view = server.turns_view()
            return [(r["label"], r["lane"]) for r in view["turns"] + view["waiting"]]

        assert lanes() == [("kim", 0), ("kim", 1)]
        hub.set_nickname("conn-a", "system")  # 이름이 무엇이든 사람이다
        assert lanes() == [("system", 0), ("kim", 1)]

    def test_the_system_turn_has_none(self):
        server, _turns = _parallel()
        assert server.renderer.lane_of(SYSTEM) is None
        server.add_turn(
            Turn("t-1", SYSTEM), opened_by="mail", stop=LinkedStop(None, bool)
        )
        assert "lane" not in server.turns_view()["turns"][0]

    def test_a_resumed_room_goes_on_counting(self, tmp_path):
        """재시작 앞의 카드는 그 번호를 지니고, 뒤에 온 사람은 그 번호를 물려받지 않는다."""
        before = WebRenderer(session_dir=str(tmp_path))
        for i, person in enumerate(("v-a", "v-b"), 1):
            before.begin_scope(
                task_id=f"t-{i}", kind="turn", agent="main", lane=before.lane_of(person)
            )
            before.end_scope(task_id=f"t-{i}", kind="turn")
        resumed = WebRenderer(session_dir=str(tmp_path))
        resumed.replay_session(SimpleNamespace(get_raw_messages=list))
        snapshot = resumed.hub.register(WebConnection(id="v"))
        assert [d["lane"] for e, d in snapshot if e == "scope_start"] == [0, 1]
        assert resumed.lane_of("v-c") == 2


class TestTheStoppedTurnsCard:
    """``scope_end`` 의 ``stopped_by`` — 정지가 그 턴의 일을 끊었을 때만, 그 이름으로."""

    @staticmethod
    def _end(work, *, by: str = "bob", session_dir=None) -> dict:
        """턴 ``t-1`` 안에서 ``work(surface)`` 를 하고 끝낸다 — 그 턴의 ``scope_end``. ``by`` 가 도중에 눌렀다."""
        server = WebServer(WebRenderer(session_dir=session_dir), token=TOKEN)
        surface = WebSurface(
            renderer=server.renderer,
            server=server,
            ctx=None,
            binding=None,
            dispatch=lambda *a: False,
        )
        turn = Turn(id="t-1", owner="conn-a")
        surface.turn_began(turn, {"mail": {}}, threading.Event())
        if by:
            assert server.stop_turn("t-1", by)
        work(surface)
        surface.turn_ended(turn)
        snapshot = server.renderer.hub.register(WebConnection(id="late"))
        (end,) = [d for e, d in snapshot if e == "scope_end"]  # 늦게 온 화면도 받는다
        return end

    @staticmethod
    def _run(**result):
        return lambda surface: surface.run_ended(ToolResult(**result))

    def test_a_cut_run_says_who(self):
        end = self._end(self._run(success=False, stopped=True))
        assert end["stopped_by"] == "bob" and end["success"] is True

    @pytest.mark.parametrize(
        ("work", "by"),
        [
            ({"success": True}, "bob"),  # 정지가 닿기 전에 답했다
            ({"success": False, "error": "LLM call failed"}, "bob"),  # 실패로 끝났다
            ({"success": False, "stopped": True}, ""),  # 누가 누른 정지가 아니다
        ],
    )
    def test_otherwise_nothing_is_said(self, work, by):
        assert "stopped_by" not in self._end(self._run(**work), by=by)

    @pytest.mark.parametrize("kind", ["agent", "skill"])
    @pytest.mark.parametrize("stopped", [True, False])
    def test_a_command_turn_too(self, kind, stopped):
        """명령(``@agent``·``/skill``)만 한 턴 — 런이 없어 명령의 끝이 말한다."""

        def work(surface):
            output = WebDispatchOutput(surface._renderer)
            if kind == "agent":
                output.agent_result("text", ok=False, stopped=stopped)
            else:
                output.skill_result("demo", "text", ok=False, stopped=stopped)

        assert ("stopped_by" in self._end(work)) is stopped

    def test_the_runs_own_end_is_the_last_word(self):
        """런 도중의 명령이 끊겼어도(그 에이전트의 ■) 런이 스스로 끝났으면 멈춘 턴이 아니다."""

        def work(surface):
            WebDispatchOutput(surface._renderer).agent_result("x", stopped=True)
            surface.run_ended(ToolResult(True))

        assert "stopped_by" not in self._end(work)

    def test_the_mark_is_that_turns_only(self):
        r = WebRenderer()
        r.turn_work_ended(cut=True)  # 턴 밖(직렬) — 아무 일도 없다
        assert r._turns_cut == set()
        for tid, cut in (("t-1", True), ("t-2", False)):
            _in_turn(r, tid, lambda c=cut: r.turn_work_ended(cut=c))
        assert r._turns_cut == set()  # 닫힌 턴의 것은 남지 않는다

    def test_resume_draws_the_name_again(self, tmp_path):
        """재개 — 새 프로세스가 사이드카(scopes.jsonl)로 다시 그린 카드에도 그 이름이 있다."""
        self._end(self._run(success=False, stopped=True), session_dir=str(tmp_path))
        resumed = WebRenderer(session_dir=str(tmp_path))
        resumed.replay_session(SimpleNamespace(get_raw_messages=list))
        snapshot = resumed.hub.register(WebConnection(id="v"))
        (end,) = [d for e, d in snapshot if e == "scope_end"]
        assert (end["task_id"], end["stopped_by"]) == ("t-1", "bob")

    def test_resume_puts_the_words_back_in_their_turns_card(self, tmp_path):
        """재개한 화면에서도 말풍선은 그 턴의 카드 안에 선다 — 살아 있을 때와 같은 ``turn_id``. 턴 밖의 말에는 없다."""
        said = {"role": "user", "author": "ann", "author_is_user": True}

        def work(surface):  # 말은 턴이 열린 뒤, 닫히기 전에 기록된다
            said["ts"] = datetime.now().astimezone().isoformat()
            surface.run_ended(ToolResult(True))

        self._end(work, session_dir=str(tmp_path))
        records = [
            {**said, "content": "in the turn", "task_id": "t-1"},
            {**said, "content": "outside"},
        ]
        resumed = WebRenderer(session_dir=str(tmp_path))
        resumed.replay_session(SimpleNamespace(get_raw_messages=lambda: records))
        snapshot = resumed.hub.register(WebConnection(id="v"))
        words = {
            d["content"]: d.get("turn_id") for e, d in snapshot if e == "user_message"
        }
        assert words == {"in the turn": "t-1", "outside": None}


class TestStoppingOneTurnInARunningRoom:
    """부팅한 ``web --concurrency-contract parallel`` 에서 — A 의 턴만 멈추고 B 의 턴은 계속 돈다(연구 브랜치
    ``TestInterrupt.test_interrupts_only_the_named_turn`` 의 이식). 멈춘 턴은 그 사람의 자리를 놓는다 — A 의 다음 말이 새
    턴을 연다(연구 브랜치 ``TestPerUserFairness.test_interrupted_turn_releases_the_gate``). 누른 사람(B)은 끊긴 A 의 턴에만
    적힌다."""

    def test_the_named_turn_stops_and_the_other_runs_on(self, tmp_path, monkeypatch):
        started = {k: threading.Event() for k in ("conn-a", "conn-b")}
        release_b = threading.Event()
        seen: dict = {}

        def a_turns(web) -> list[str]:
            """A 의 모델 호출이 돈 턴 스레드들 — 호출 차례대로."""
            return [name for owner, name in web.provider.calls if owner == "conn-a"]

        def scenario(web):
            said = {
                "conn-a": web.say("conn-a", "TASK-A", "ann")["id"],
                "conn-b": web.say("conn-b", "TASK-B", "bob")["id"],
            }
            assert started["conn-a"].wait(_BOUND) and started["conn-b"].wait(_BOUND)
            client = web.client()
            listed = client.get(f"/api/turns?token={web.server.token}").json()
            by_owner = {t["owner"]: t for t in listed["turns"]}
            seen["labels"] = {o: t["label"] for o, t in by_owner.items()}
            seen["opened_by"] = (
                {o: t["opened_by"] for o, t in by_owner.items()},
                said,
            )
            a_id, b_id = by_owner["conn-a"]["id"], by_owner["conn-b"]["id"]
            url, bob = (
                f"/api/turn/{a_id}/stop?token={web.server.token}",
                {"viewer": "bob-1"},
            )
            r = client.post(url, json=bob)
            seen["response"] = (r.status_code, r.json(), a_id)
            _until(
                lambda: [t.id for t in web.server.main_input.post.turns()] == [b_id],
                "A's turn closes while B's stays open",
            )
            seen["after"] = client.get(f"/api/turns?token={web.server.token}").json()
            seen["again"] = client.post(url, json=bob).status_code
            web.say("conn-a", "TASK-A2", "ann")  # B 는 아직 돈다
            _until(lambda: len(a_turns(web)) == 2, "A's next words run")
            seen["a_turns"] = (a_turns(web), a_id)
            release_b.set()
            _until(lambda: web.server.main_input.post.turns() == (), "B finishes")
            seen["ends"] = {
                d["task_id"]: d.get("stopped_by") for d in web.events("scope_end")
            }
            seen["b_id"] = b_id

        _boot(
            tmp_path,
            monkeypatch,
            scenario,
            "--concurrency-contract",
            "parallel",
            scripts={
                "conn-a": [_held_until_stopped(started["conn-a"])],
                "conn-b": [_held_until(release_b, started["conn-b"])],
            },
        )
        status, body, a_id = seen["response"]
        assert status == 200 and body == {"stopped": True, "turn": a_id}
        assert seen["labels"] == {"conn-a": "ann", "conn-b": "bob"}
        opened_by, said = seen["opened_by"]
        assert opened_by == said  # 그 턴을 연 말의 u-N — 표면이 건다
        assert [t["owner"] for t in seen["after"]["turns"]] == ["conn-b"]
        assert seen["again"] == 404  # 닫힌 턴
        ends = seen["ends"]
        assert ends.pop(a_id) == "bob-1"
        assert seen["b_id"] in ends and set(ends.values()) == {None}
        (first, second), a_id = seen["a_turns"]
        assert first == f"main-{a_id}" and second != first  # 새 턴


# ── "Stop everything" 의 조용함 (연구 브랜치 TestStopAllParallel 의 이식) ─────────


class TestQuietStops:
    def test_the_rooms_quiet_flag_quiets_every_turn_linked_to_it(self):
        quiet: weakref.WeakSet = weakref.WeakSet()
        room, fresh_room = threading.Event(), threading.Event()
        a, b = LinkedStop(room, lambda: False), LinkedStop(room, lambda: False)
        c = LinkedStop(fresh_room, lambda: False)
        quiet.add(room)
        assert agent_stop.stopped_quietly(a, quiet)
        assert agent_stop.stopped_quietly(b, quiet)
        assert not agent_stop.stopped_quietly(c, quiet)  # 그 뒤의 방
        assert agent_stop.stopped_quietly(
            room, quiet
        )  # 직렬 — 런의 플래그가 곧 방의 것
        assert not agent_stop.stopped_quietly(threading.Event(), quiet)
        assert not agent_stop.stopped_quietly(None, quiet)
        assert not agent_stop.stopped_quietly(LinkedStop(None, lambda: False), quiet)

    def test_stop_everything_marks_the_rooms_flag_before_setting_it(self):
        server = WebServer(WebRenderer(), token=TOKEN)
        seen: list = []

        class _Room(threading.Event):
            def set(self):
                seen.append(self in registry.quiet_stops)
                super().set()

        registry = SimpleNamespace(quiet_stops=weakref.WeakSet())
        server.agent_registry = registry
        assert server.trigger_stop(quiet=True) is False  # 도는 것이 없다
        room = _Room()
        server.set_stop_handle(room)
        assert server.trigger_stop(quiet=True) is True
        assert seen == [True]  # 멈춘 런이 회신을 갚을 때 이미 조용하다

    def test_a_dropped_stop_leaves_the_registrys_quiet_set(self, tmp_path):
        """ "Stop everything" 이 레지스트리의 집합에 넣은 방의 플래그는 그 런들이 놓으면 빠진다 — 집합이 세션 내내
        자라지 않는다."""
        import gc

        server = WebServer(WebRenderer(), token=TOKEN)
        server.agent_registry = reg = make_registry(tmp_path)
        room = threading.Event()
        server.set_stop_handle(room)
        assert server.trigger_stop(quiet=True)
        assert list(reg.quiet_stops) == [room]
        server.set_stop_handle(None)
        del room
        gc.collect()
        assert list(reg.quiet_stops) == []

    def test_another_persons_turn_does_not_rearm_the_wake(self, monkeypatch):
        """A·B 의 턴이 돌 때 "Stop everything" — A 가 아직 정리하는 동안 C 의 턴이 열리고(새 방의 플래그), C 는 자기
        턴 하나의 정지로 멈춘다. A·B 의 정지 회신은 C 가 열린 뒤에 갚아도 조용하고, C 의 것은 깨운다(턴 하나의
        정지)."""
        woke: dict[str, bool] = {}
        monkeypatch.setattr(
            agent_stop,
            "answer_main_debts",
            lambda registry, records, *, origin_turn, wakes, by="user": (
                woke.__setitem__(origin_turn, wakes) or 0
            ),
        )

        class _Quiet(_Registry):
            def __init__(self):
                super().__init__()
                self.quiet_stops = weakref.WeakSet()

            answer_main_debts_as_stopped = AgentRegistry.answer_main_debts_as_stopped

        both = threading.Barrier(3, timeout=_BOUND)
        a_stopped, release_a, c_in = (
            threading.Event(),
            threading.Event(),
            threading.Event(),
        )
        starts: dict = {}

        def run_main(start):
            starts[start.query] = start
            if start.query == "C":
                c_in.set()
            else:
                both.wait()
            _until(start.stop_event.is_set, "the stop")
            if start.query == "A":
                a_stopped.set()
                assert release_a.wait(_BOUND)
            return ToolResult(False, error="stopped", stopped=True)

        surface, reg, mi = FakeSurface(), _Quiet(), MainInput()
        server = WebServer(WebRenderer(), token=TOKEN)
        server.agent_registry = reg
        pump = _actor(mi, run_main, surface=surface, registry=reg)
        with _pumping(pump, mi) as errors:
            mi.enqueue("conn-a", "A", origin_turn="")
            mi.enqueue("conn-b", "B", origin_turn="")
            both.wait()
            server.set_stop_handle(surface.bound_stop())
            assert server.trigger_stop(quiet=True)  # ■ Stop everything
            assert a_stopped.wait(_BOUND)
            _until(lambda: starts["B"].origin_turn in woke, "B settles")
            mi.enqueue("conn-c", "C", origin_turn="")
            assert c_in.wait(_BOUND)
            starts["C"].stop_event.set()  # C 의 턴 하나만 — `/api/turn/{id}/stop`
            _until(lambda: starts["C"].origin_turn in woke, "C settles")
            release_a.set()
            _until(lambda: mi.post.turns() == (), "every turn closes")
        assert errors == []
        assert woke == {
            starts["A"].origin_turn: False,
            starts["B"].origin_turn: False,
            starts["C"].origin_turn: True,
        }


# ── 사람의 정체 ───────────────────────────────────────────────


class TestPersonIdentity:
    @pytest.mark.parametrize(
        "value",
        [
            "system",
            "SYSTEM",
            "main",
            "user",
            "agent",
            "t-3",
            "u-12",
            "n-1",
            "r-x",
            "q-1",
            "c-1",
            "agent:helper",
            "user:ann",
            "",
            "-lead",
            "a" * 65,
            "has space",
            7,
            None,
        ],
    )
    def test_reserved_or_malformed_ids_are_refused(self, value):
        assert person_id_refusal(value) != ""

    @pytest.mark.parametrize("value", ["v3f9a", "conn-a", "a" * 64, "9b", "x_y-z"])
    def test_plain_ids_are_taken(self, value):
        assert person_id_refusal(value) == ""

    @pytest.mark.parametrize("viewer", ["system", "t-1", "a:b", "x" * 65])
    def test_the_stream_refuses_a_reserved_viewer(self, viewer):
        server = WebServer(WebRenderer(), token=TOKEN)

        async def one_event(
            conn, *, cursor=None
        ):  # 받아들였다면 끝없는 스트림 대신 한 이벤트로 끝난다
            yield {"event": "identity", "data": "{}"}

        server.stream_events = one_event
        r = _client(server).get(f"/api/stream?token={TOKEN}&viewer={viewer}")
        assert r.status_code == 400 and r.json()["detail"].startswith("viewer ")

    @pytest.mark.parametrize(
        ("parallel", "viewer", "registered"),
        [
            (True, "v3f9a", "v3f9a"),
            (True, "", ""),
            (False, "v3f9a", ""),  # 직렬 방은 검사만 하고 버린다 — 접속이 사람이다
            (False, "", ""),
        ],
    )
    def test_the_stream_registers_the_viewer(self, parallel, viewer, registered):
        """병렬 방은 처음부터(펌프의 턴 장부가 서기 전에도 — ``parallel``) 스트림의 viewer 를 그 접속의 사람으로 건다."""
        server = WebServer(WebRenderer(), token=TOKEN, parallel=parallel)
        assert server.parallel_turns is parallel
        conns: list = []

        async def one_event(conn, *, cursor=None):
            conns.append(conn)
            yield {"event": "identity", "data": "{}"}

        server.stream_events = one_event
        query = f"&viewer={viewer}" if viewer else ""
        r = _client(server).get(f"/api/stream?token={TOKEN}{query}")
        assert r.status_code == 200
        (conn,) = conns
        assert conn.viewer == registered and conn.id and conn.id != viewer

    @pytest.mark.parametrize("conn_id", ["system", "t-1", "agent:x", 5])
    def test_input_refuses_a_reserved_conn_id(self, conn_id):
        server = WebServer(WebRenderer(), token=TOKEN)
        r = _client(server).post(
            f"/api/input?token={TOKEN}",
            json={"kind": "chat", "content": "hi", "conn_id": conn_id},
        )
        assert r.status_code == 400 and r.json()["detail"].startswith("conn_id ")
        assert server.main_input.snapshot() == []

    def test_a_reload_is_the_same_person_and_their_report_reaches_them(self):
        """viewer V 의 접속이 말하고 끊긴 뒤 새 접속(같은 V)으로 다시 붙는다 — 이름이 돌아오고, 말의 주인도, 옛 접속 때
        시작한 일의 보고(``main:V``)가 여는 턴의 주인도 V 다. 두 탭(같은 V)도 한 사람이다."""
        server, turns = _parallel(max_concurrent=1)
        hub = server.renderer.hub
        first = WebConnection(id="c1", viewer="v1")
        hub.register(first)
        hub.set_nickname("c1", "ann")
        server.enqueue("c1", "start the job")
        turn, _ = server.main_input.wait_to_open_turn(turns, timeout=0)
        assert turn.owner == "v1"
        server.main_input.close_turn(turns, turn.id)
        hub.unregister(first)
        assert hub.person_name("v1") == "ann"  # 끊긴 뒤에도 그 사람의 이름
        second = WebConnection(id="c2", viewer="v1")
        hub.register(second)
        tab = WebConnection(id="c3", viewer="v1")
        hub.register(tab)
        assert hub.nickname_for("c2") == "ann"  # 돌아온 브라우저는 제 이름을 되찾는다
        assert hub.person_of("c2") == hub.person_of("c3") == "v1"
        server.main_input.post.deliver(
            replace(
                envelope.system("m-1", "job", MAIN, "job #1 finished"), turn_owner="v1"
            )
        )
        server.enqueue("c3", "and then?")
        assert server.main_input.post.waiting_owners(MAIN) == ("v1",)
        report_turn, _opened = server.main_input.wait_to_open_turn(turns, timeout=0)
        assert report_turn.owner == "v1"
        assert server.renderer.person_label("v1") == "ann"

    def test_without_a_viewer_the_connection_is_the_person(self):
        server, turns = _parallel()
        hub = server.renderer.hub
        hub.register(WebConnection(id="c1"))
        assert hub.person_of("c1") == "c1"
        assert hub.person_of("gone") == "gone"  # 끊긴 접속·API 호출자
        server.enqueue("c1", "hi")
        turn, _ = server.main_input.wait_to_open_turn(turns, timeout=0)
        assert turn.owner == "c1"

    def test_renaming_follows_the_person(self):
        server = WebServer(WebRenderer(), token=TOKEN)
        hub = server.renderer.hub
        hub.register(WebConnection(id="c1", viewer="v1"))
        assert hub.set_nickname("c1", "zed")
        assert hub.person_name("v1") == "zed"
        assert server.renderer.person_label("v1") == "zed"
        assert server.renderer.person_label("nobody") == "?"

    def test_a_returning_viewer_gets_its_default_name_back(self):
        hub = WebRenderer().hub
        first = WebConnection(id="c1", viewer="v1")
        hub.register(first)
        name = hub.nickname_for("c1")  # 바꾸지 않은 기본 이름
        hub.unregister(first)
        hub.register(WebConnection(id="c2", viewer="v1"))
        assert hub.nickname_for("c2") == name

    def test_an_assigned_name_is_never_held_by_another_open_person(self, monkeypatch):
        """기본 이름 뽑기의 차례 — 아무도 갖지 않고 기억되지도 않은 이름, 없으면 열린 사람이 갖지 않은 이름(끊긴 브라우저가
        기억해 둔 이름도 된다), 그것도 없으면 ``<이름> #<k>``. 돌아온 브라우저의 이름을 그 사이 다른 열린 사람이 갖고
        있으면 새로 뽑고, 그것이 그 브라우저의 이름이 된다."""
        monkeypatch.setattr(web_hub_mod, "_NICKNAMES", ["Ann", "Bob", "Cat"])
        # 뽑기는 후보의 맨 앞 — 차례가 그대로 보인다
        monkeypatch.setattr(
            web_hub_mod, "random", SimpleNamespace(choice=lambda c: c[0])
        )
        hub = WebRenderer().hub

        def name(conn_id, viewer=""):
            hub.register(WebConnection(id=conn_id, viewer=viewer))
            return hub.nickname_for(conn_id)

        away = WebConnection(id="c1", viewer="v1")
        hub.register(away)
        assert hub.nickname_for("c1") == "Ann"
        hub.unregister(away)
        assert name("c2") == "Bob"  # 기억된 이름(Ann)보다 아무도 모르는 이름이 먼저
        assert name("c3") == "Cat"
        assert name("c4") == "Ann"  # 남은 것이 끊긴 브라우저의 이름뿐이면 그것도 준다
        assert name("c5", "v1") == "Ann #4"  # 돌아왔는데 Ann 은 c4 의 것이다
        assert hub.person_name("v1") == "Ann #4"  # 새 이름이 그 브라우저의 이름이 된다

    def test_the_fallback_counts_past_names_held(self, monkeypatch):
        """풀이 바닥나면 ``<이름> #<k>`` — ``k`` 가 열린 사람의 이름과 겹치면 더 센다(``#<열린 수+1>`` 은 떠난 사람
        뒤에 겹칠 수 있다)."""
        monkeypatch.setattr(web_hub_mod, "_NICKNAMES", ["Ann"])
        hub = WebRenderer().hub
        conns = [WebConnection(id=f"c{i}") for i in range(1, 4)]
        for conn in conns:
            hub.register(conn)
        assert [hub.nickname_for(c.id) for c in conns] == ["Ann", "Ann #2", "Ann #3"]
        hub.unregister(conns[1])
        hub.register(WebConnection(id="c4"))  # 열린 수 2 → "#3" 은 c3 의 것이다
        assert hub.nickname_for("c4") == "Ann #4"

    def test_no_two_open_people_share_an_assigned_name(self, monkeypatch):
        """풀(20)보다 많은 브라우저가 오가도 — 돌아오는 브라우저, 이름 없는 접속, 한 사람의 탭 여럿 — 열린 사람들의
        이름은 서로 다르고, 한 사람의 탭은 한 이름이다."""
        monkeypatch.setattr(web_hub_mod, "random", random.Random(7))
        hub = WebRenderer().hub
        steps, open_conns = random.Random(16), []
        for i in range(400):
            if open_conns and steps.random() < 0.45:
                hub.unregister(open_conns.pop(steps.randrange(len(open_conns))))
            else:
                viewer = steps.choice([f"v{steps.randrange(40)}", ""])
                conn = WebConnection(id=f"c{i}", viewer=viewer)
                hub.register(conn)
                open_conns.append(conn)
            names = {}
            for c in open_conns:
                names.setdefault(c.viewer or c.id, set()).add(hub.nickname_for(c.id))
            assert all(len(n) == 1 for n in names.values()), i
            flat = [n for ns in names.values() for n in ns]
            assert len(set(flat)) == len(flat), i
        assert len(hub._viewer_names) > len(web_hub_mod._NICKNAMES)

    def test_a_chosen_name_may_be_taken(self):
        """사람이 고른 이름은 겹쳐도 그 사람의 것이다 — 겹치지 않는 것은 주는 이름뿐이다. 그 사람의 다른 탭도 그
        이름이다(와 있는 사람이라 새로 뽑지 않는다); 떠났다 돌아오면 그 이름은 남이 갖고 있으니 새로 뽑는다."""
        hub = WebRenderer().hub
        hub.register(WebConnection(id="c1"))
        tab = WebConnection(id="c2", viewer="v2")
        hub.register(tab)
        taken = hub.nickname_for("c1")
        assert hub.set_nickname("c2", taken)
        assert hub.nickname_for("c2") == taken
        hub.register(WebConnection(id="c3", viewer="v2"))
        assert hub.nickname_for("c3") == taken
        hub.unregister(tab)
        hub.unregister(hub._connections[-1])
        hub.register(WebConnection(id="c4", viewer="v2"))
        assert hub.nickname_for("c4") != taken
        assert hub.person_name("v2") == hub.nickname_for("c4")

    def test_a_viewer_first_heard_through_input_gets_a_real_name(self):
        """스트림 없이 말로 먼저 알려진 viewer(이름 없이 기억된다 — `note_viewer`)가 스트림을 열면 기본 이름을 받는다."""
        server, _turns = _parallel()
        r = _client(server).post(
            f"/api/input?token={TOKEN}",
            json={"kind": "chat", "content": "hi", "viewer": "v9"},
        )
        assert r.status_code == 200
        hub = server.renderer.hub
        assert hub.person_name("v9") == "?"
        hub.register(WebConnection(id="c9", viewer="v9"))
        assert hub.nickname_for("c9") in web_hub_mod._NICKNAMES
        assert hub.person_name("v9") == hub.nickname_for("c9")

    def test_a_name_belongs_to_the_person(self):
        """뷰어가 있으면 이름은 사람의 것 — 한 탭에서 바꾸면 그 사람의 다른 탭도, 턴 카드의 제목도(말을 보낸 탭의 옛
        이름이 아니라) 따른다. 뷰어가 없으면 접속마다다(종전과 같다)."""
        server, turns = _parallel()
        hub = server.renderer.hub
        conns = {
            cid: WebConnection(id=cid, viewer=viewer)
            for cid, viewer in (("c1", "v1"), ("c2", "v1"), ("c3", ""), ("c4", ""))
        }
        for conn in conns.values():
            hub.register(conn)
        hub.set_nickname("c1", "ann")
        hub.set_nickname("c3", "cat")
        assert [hub.nickname_for(c) for c in ("c1", "c2", "c3")] == ["ann"] * 2 + [
            "cat"
        ]
        assert hub.nickname_for("c4") != "cat"
        roster = [
            d for e, d in hub.register(WebConnection(id="probe")) if e == "viewers"
        ][-1]
        assert {v["id"]: v["name"] for v in roster["viewers"]}["c2"] == "ann"
        surface = WebSurface(
            renderer=server.renderer,
            server=server,
            ctx=None,
            binding=None,
            dispatch=lambda *a: False,
        )
        assert server.enqueue("c2", "hello")["nickname"] == "ann"
        server.enqueue("c3", "meow")
        hub.set_nickname("c1", "zed")  # 말이 선 뒤에 사람이 이름을 바꿨다
        hub.unregister(conns["c3"])  # 뷰어 없는 옛 접속은 끊겼다 — 그 말의 이름으로
        titles = []
        for _ in range(2):
            turn, opened = server.main_input.wait_to_open_turn(turns, timeout=0)
            surface.turn_began(turn, opened, threading.Event())
            surface.turn_ended(turn)
            server.main_input.close_turn(turns, turn.id)
            title = next(
                d["agent"]
                for e, d in hub.register(WebConnection(id=f"p-{turn.id}"))
                if e == "scope_start" and d["task_id"] == turn.id
            )
            titles.append(title.rsplit(" · ", 1)[-1])
        assert titles == ["zed", "cat"]

    def test_two_tabs_share_a_person_but_cancel_only_their_own_words(self):
        """대기열 취소의 소유권은 말과 접속의 것이다(D4) — 같은 사람의 다른 탭도 남의 말을 거두지 못한다."""
        server, _turns = _parallel()
        hub = server.renderer.hub
        hub.register(WebConnection(id="c1", viewer="v1"))
        hub.register(WebConnection(id="c2", viewer="v1"))
        said = server.enqueue("c1", "from tab one")
        assert said["conn_id"] == "c1" and said["person"] == "v1"
        assert server.cancel_pending("c2", said["id"]) is False
        assert server.cancel_pending("c1", said["id"]) is True

    @pytest.mark.parametrize(
        ("field", "value"),
        [("conn_id", "system"), ("viewer", "system"), ("viewer", "t-2")],
    )
    def test_a_confirm_command_checks_the_sender_first(self, field, value):
        """확인 명령은 줄 서지 않고 그 자리에서 답한다 — 그 길도 보낸 사람의 이름을 먼저 가린다."""
        server = WebServer(WebRenderer(), token=TOKEN)
        server.agent_registry = registry = MagicMock()
        r = _client(server).post(
            f"/api/input?token={TOKEN}",
            json={"kind": "chat", "content": "/approve c-1", field: value},
        )
        assert r.status_code == 400 and r.json()["detail"].startswith(f"{field} ")
        assert registry.method_calls == []

    def test_input_names_its_person_past_a_closed_stream(self):
        """새로고침 경합 — 말이 닿기 전에 그 탭의 스트림이 닫혔다. 말이 실은 ``viewer`` 가 사람이다(타이머 없이)."""
        server, turns = _parallel()
        hub = server.renderer.hub
        conn = WebConnection(id="c1", viewer="v1")
        hub.register(conn)
        hub.set_nickname("c1", "ann")
        hub.unregister(conn)
        client = _client(server)
        for body in (
            {"conn_id": "c1", "viewer": "v1"},
            {"conn_id": "c1"},  # viewer 없이는 끊긴 접속이 사람이다(종전)
        ):
            r = client.post(
                f"/api/input?token={TOKEN}",
                json={"kind": "chat", "content": "hi", **body},
            )
            assert r.status_code == 200
        first, second = server.main_input.snapshot()
        assert (first["nickname"], first["person"], first["conn_id"]) == (
            "ann",
            "v1",
            "c1",
        )
        assert second["nickname"] == "?" and "person" not in second
        owners = []
        for _ in range(2):
            turn, _opened = server.main_input.wait_to_open_turn(turns, timeout=0)
            owners.append(turn.owner)
        assert owners == ["v1", "c1"]

    def test_a_confirm_command_answers_as_its_person(self):
        """확인 명령도 말이 실은 ``viewer`` 의 이름으로 답한다 — 스트림이 먼저 닫혔어도."""
        server, _turns = _parallel()
        server.agent_registry = registry = MagicMock()
        registry.answer_confirm.return_value = ""
        hub = server.renderer.hub
        conn = WebConnection(id="c1", viewer="v1")
        hub.register(conn)
        hub.set_nickname("c1", "ann")
        hub.unregister(conn)
        r = _client(server).post(
            f"/api/input?token={TOKEN}",
            json={
                "kind": "chat",
                "content": "/approve c-1",
                "conn_id": "c1",
                "viewer": "v1",
            },
        )
        assert r.status_code == 200
        assert registry.answer_confirm.call_args.kwargs["by"] == "user:ann"

    def test_an_api_caller_names_itself(self):
        """스트림 없는 호출자(벤치)는 ``viewer`` 로 자기를 댄다 — 화면은 id 대신 ``someone`` 이라 부르고, 모델이 읽는
        저자는 이름 없는 호출자처럼 ``?`` 다."""
        server, turns = _parallel()
        client = _client(server)
        r = client.post(
            f"/api/input?token={TOKEN}",
            json={"kind": "chat", "content": "go", "viewer": "bench-1"},
        )
        assert r.status_code == 200
        (item,) = server.main_input.snapshot()
        assert item["nickname"] == "?" and item["person"] == "bench-1"
        turn, opened = server.main_input.wait_to_open_turn(turns, timeout=0)
        assert turn.owner == "bench-1"
        server.add_turn(turn, opened_by=opened["message"]["id"], stop=threading.Event())
        (listed,) = client.get(f"/api/turns?token={TOKEN}").json()["turns"]
        assert (listed["owner"], listed["label"]) == ("bench-1", "someone")
        bad = client.post(
            f"/api/input?token={TOKEN}",
            json={"kind": "chat", "content": "go", "viewer": "user:x"},
        )
        assert bad.status_code == 400 and bad.json()["detail"].startswith("viewer ")
        assert server.main_input.snapshot() == []

    def test_a_requeued_command_stays_its_persons(self):
        """실행이 받지 않아 말로 다시 서는 명령(`runtime.route_or_requeue`)도 그 사람의 것이다."""
        from agent_cli.runtime import route_or_requeue

        mi = MainInput()
        said = mi.enqueue("c1", "/later", nickname="ann", person="v1", origin_turn="")
        assert mi.post.withdraw(MAIN, said["id"]) is not None
        assert not route_or_requeue(
            mi, FakeSurface(), lambda *a: False, said, origin_turn=""
        )
        (env,) = mi.post.words(MAIN)
        assert env.turn_owner == "v1" and mi.item_of(env)["person"] == "v1"


# ── 📋 띠의 기다리는 회신 ──────────────────────────────────────


class TestAwaitedRepliesOutliveTheTurn:
    @pytest.fixture
    def reg(self, tmp_path):
        r = make_registry(tmp_path)
        session_slots.set_agent_registry(r)
        try:
            yield r
        finally:
            session_slots.set_agent_registry(None)
            r.shutdown_all()

    def _turn(self, reg, owner: str, eid: str) -> Turn:
        reg._post.deliver(
            envelope.words(
                eid, owner, MAIN, f"words {eid}", turn_owner=owner, origin_turn=""
            )
        )
        turn, _ = reg._post.next_turn(
            MAIN,
            timeout=0,
            limit=4,
            new_id=lambda: item_ids.next_id(item_ids.TURN),
        )
        return turn

    def test_the_persons_next_turn_shows_what_the_closed_turn_awaits(self, reg):
        agent = _workerless(reg, "a")
        t1 = self._turn(reg, "user:alice", "u-a1")
        _receipt, err = reg.message_handler(MAIN)("a", "which file?", True, t1.id)
        assert not err
        (asked,) = reg.awaited_replies(t1.id)
        reg.run_ended(MAIN, [], origin_turn=t1.id)
        reg._post.close_turn(t1.id)
        t2 = self._turn(reg, "user:alice", "u-a2")
        bob = self._turn(reg, "user:bob", "u-b1")
        port = reg.question_port(None)
        assert [r["id"] for r in port.awaited_on_screen(origin_turn=t2.id)] == [
            asked["id"]
        ]
        assert port.awaited(origin_turn=t2.id) == []  # 모델의 꼬리는 턴마다
        assert port.awaited_on_screen(origin_turn=bob.id) == []  # 다른 사람의 것
        led = Ledger()
        led.bind_questions(port, origin_turn=t2.id)
        snap = led.snapshot(1)
        first = snap["items"][0]
        assert (first["id"], first["source"]) == (asked["id"], "awaiting")
        # 회신이 오면 빠진다 — 에이전트가 요청을 집고(`_pick_up` 의 길) 갚는다
        agent.state = "busy"
        reg.absorb_pending(agent)
        (debt,) = reg.reply_debts("agent:a", origin_turn="")
        assert reg.pay_debt("agent:a", debt, "it is x.py") == ""
        assert port.awaited_on_screen(origin_turn=t2.id) == []

    def test_a_turn_without_a_known_owner_shows_its_own(self, reg):
        assert reg.person_awaited_replies("t-404") == []

    def test_the_band_keeps_the_awaited_items_of_a_closed_turn(self, tmp_path):
        r = WebRenderer(session_dir=str(tmp_path))
        awaiting = {"id": "r-5", "turns": 1, "source": "awaiting"}
        r.open_items(
            {
                "items": [awaiting, {"id": "u-4", "turns": 1, "source": "request"}],
                "budget": {"left": 1, "total": 3},
            },
            owner="main:conn-a",
        )
        r.open_items(
            {
                "items": [{"id": "u-6", "turns": 1}],
                "budget": {"left": 3, "total": 3},
            },
            owner="main:conn-b",
        )
        r.close_open_items("main:conn-a")
        band = r.hub.sticky_payload("open_items")
        assert [it["id"] for it in band["items"]] == ["r-5", "u-6"]
        # 끝난 런의 예산은 재지 않는다
        assert band["budget"] == {"left": 3, "total": 3}
        assert read_status_file(tmp_path)["open_items"]["ids"] == ["r-5", "u-6"]
        # 그 사람의 다음 턴의 장부가 덮는다 — 회신이 오면 빠진다
        r.open_items(
            {"items": [], "budget": {"left": 3, "total": 3}}, owner="main:conn-a"
        )
        assert [it["id"] for it in r.hub.sticky_payload("open_items")["items"]] == [
            "u-6"
        ]

    def test_a_closed_turn_with_only_awaited_items_alone_keeps_the_band(self):
        r = WebRenderer()
        r.open_items(
            {
                "items": [{"id": "r-5", "turns": 1, "source": "awaiting"}],
                "budget": {"left": 2, "total": 3},
            },
            owner="main:conn-a",
        )
        r.close_open_items("main:conn-a")
        assert r.hub.sticky_payload("open_items") == {
            "items": [{"id": "r-5", "turns": 1, "source": "awaiting", "hidx": None}],
            "budget": {"left": 2, "total": 3},
        }


# ── 레코드보다 먼저 그린 카드의 서수 ─────────────────────────────


class TestCardsDrawnBeforeTheirRecord:
    def _events(self, r: WebRenderer, name: str) -> list[dict]:
        snap = r.hub.register(WebConnection(id=f"probe-{name}"))
        return [d for e, d in snap if e == name]

    def test_a_turns_card_binds_to_its_own_record_past_another_turns(self, tmp_path):
        r = WebRenderer()
        set_renderer(r)
        ctx = ContextManager(tmp_path / "s")
        a, b = _Turn(ctx, "t-1"), _Turn(ctx, "t-2")
        try:
            a.do(lambda: r.push_user_message("[ann]: A", hidx=ctx.card_ordinal()))
            b.do(
                lambda: ctx.add({"role": "user", "content": "B"})
            )  # 사이에 든 B 의 레코드
            a.do(lambda: ctx.add({"role": "user", "content": "A"}))
            a.do(
                lambda: ctx.add({"role": "assistant", "content": "A2"})
            )  # 묶을 것 없음
        finally:
            a.close()
            b.close()
        (card,) = self._events(r, "user_message")
        assert "hidx" not in card and isinstance(card["card"], int)
        (bound,) = self._events(r, "card_hidx")
        assert bound["cards"] == [card["card"]]
        records = (tmp_path / "s" / "history.jsonl").read_text("utf-8").splitlines()
        assert '"content": "A"' in records[bound["hidx"]].replace('":"', '": "')
        assert bound["hidx"] == 1  # 예전의 `next_ordinal` 은 0(B 의 것)을 가리켰다

    def test_serial_cards_carry_the_next_ordinal_and_no_key(self, tmp_path):
        r = WebRenderer()
        set_renderer(r)
        ctx = ContextManager(tmp_path / "s")
        ctx.add({"role": "user", "content": "before"})
        r.push_user_message("[ann]: hi", hidx=ctx.card_ordinal())
        ctx.add({"role": "user", "content": "hi"})
        (card,) = self._events(r, "user_message")
        assert card["hidx"] == 1 and "card" not in card
        assert self._events(r, "card_hidx") == []

    def test_a_known_ordinal_cancels_a_pending_wait(self, tmp_path):
        r = WebRenderer()
        set_renderer(r)
        r.card_awaits_record("t-1")
        r.note_record(4)  # 뒤에 그리는 카드 — 서수를 안다
        r.push_user_message("x")
        (card,) = self._events(r, "user_message")
        assert card["hidx"] == 4 and "card" not in card

    def test_a_wait_drops_an_ordinal_noted_before_it(self):
        """레코드를 기다리게 된 스레드는 그 전에 받아 둔 서수를 버린다 — 열쇠 카드 다음의 카드가 옛 서수를 주워 남의
        레코드를 가리키지 않게."""
        r = WebRenderer()
        r.note_record(3)
        r.card_awaits_record("t-1")
        r.push_user_message("keyed")
        r.push_user_message("next")
        keyed, nxt = self._events(r, "user_message")
        assert "card" in keyed and "hidx" not in keyed
        assert "hidx" not in nxt and "card" not in nxt

    def test_a_closed_turn_forgets_its_waiting_cards(self):
        r = WebRenderer()
        r.card_awaits_record("t-1")
        r.push_user_message("x")  # 열쇠를 받는다
        r.card_awaits_record("t-1")  # 그리지 않은 카드
        r.turn_closed("t-1")
        r.turn_record_added("t-1", 9)
        assert self._events(r, "card_hidx") == []
        r.push_user_message("y")
        (_, second) = self._events(r, "user_message")
        assert "card" not in second  # 기다림도 잊었다

    def test_a_card_waiting_for_a_record_does_not_lend_its_container(self):
        """기다리는 카드 안에서 열릴 인라인 스코프가 앞 카드의 서수를 "나를 부른 레코드" 로 싣지 않는다."""
        r = WebRenderer()
        r.note_record(3)
        r.push_user_message("first")
        r.card_awaits_record("t-1")
        r.push_user_message("second")
        r.begin_scope(task_id="sk-1", kind="skill", label="s")
        r.end_scope(task_id="sk-1", kind="skill")
        (start,) = self._events(r, "scope_start")
        (_, second) = self._events(r, "user_message")
        assert start.get("hidx") is None and start["card"] == second["card"]

    def test_a_scope_opened_from_a_waiting_card_is_bound_with_it(self, tmp_path):
        """턴의 카드가 레코드를 기다리는 동안 연 스코프는 그 카드의 열쇠를 싣고 같은 ``card_hidx`` 로 묶인다. 묶인 뒤에
        연 스코프는 서수를 곧바로 싣는다. 재개(사이드카)도 그 스코프에 서수를 준다 — 열쇠는 이 프로세스의 것이라 싣지
        않는다."""
        r = WebRenderer(session_dir=str(tmp_path))

        def work():
            r.card_awaits_record("t-1")
            r.push_user_message("[ann]: run the skill")
            r.begin_scope(task_id="sk-1", kind="skill", label="s")
            r.end_scope(task_id="sk-1", kind="skill")
            r.turn_record_added("t-1", 5)
            r.begin_scope(task_id="sk-2", kind="skill", label="s")
            r.end_scope(task_id="sk-2", kind="skill")

        _in_turn(r, "t-1", work)
        (card,) = self._events(r, "user_message")
        starts = {d["task_id"]: d for d in self._events(r, "scope_start")}
        assert starts["sk-1"]["card"] == card["card"] and "hidx" not in starts["sk-1"]
        assert starts["sk-2"]["hidx"] == 5 and "card" not in starts["sk-2"]
        (bound,) = self._events(r, "card_hidx")
        assert (bound["cards"], bound["hidx"]) == ([card["card"]], 5)
        replayed = {
            d["task_id"]: d
            for _ts, e, d in r._scope_replay_events()
            if e == "scope_start"
        }
        assert replayed["sk-1"]["hidx"] == 5 and "card" not in replayed["sk-1"]
        assert replayed["sk-2"]["hidx"] == 5
        assert "hidx" not in replayed["t-1"]

    @pytest.mark.parametrize("ending", ["bound", "closed"])
    def test_the_key_books_change_under_the_renderer_lock(self, ending):
        """카드·스코프의 열쇠 장부를 묶기(`turn_record_added`)와 잊기(`turn_closed`)는 렌더러 락 안에서 바꾼다 —
        `begin_scope` 가 같은 락 안에서 그 장부를 읽고 단다. 다른 턴의 스레드가 그 사이에 바꾸면 스코프가 이미 걷힌
        열쇠에 달려 묶이지 않는다."""
        r = WebRenderer()
        lock = _HeldLock()
        changes: list[tuple[str, bool]] = []

        def work():
            r.card_awaits_record("t-1")
            r.push_user_message("[ann]: run the skill")
            r.begin_scope(task_id="sk-1", kind="skill", label="s")
            r.end_scope(task_id="sk-1", kind="skill")
            r._lock = lock
            for book in (
                "_cards_awaiting",
                "_card_container",
                "_container_card",
                "_container_hidx",
                "_scopes_awaiting",
            ):
                setattr(r, book, _WatchedBook(getattr(r, book), book, lock, changes))
            if ending == "bound":
                r.turn_record_added("t-1", 5)
            else:
                r.turn_closed("t-1")
            return list(changes)

        seen = _in_turn(r, "t-1", work)
        expected = {"_cards_awaiting", "_card_container", "_scopes_awaiting"}
        if ending == "bound":
            expected |= {"_container_card", "_container_hidx"}
        assert {book for book, _held in seen} == expected
        assert all(held for _book, held in seen), seen

    def test_a_later_card_that_knows_its_record_keeps_lending_it(self):
        """열쇠 카드 뒤에 서수를 아는 카드가 그려졌으면, 앞 카드가 나중에 묶여도 그 뒤 스코프는 뒤 카드의 서수를 싣는다."""
        r = WebRenderer()

        def work():
            r.card_awaits_record("t-1")
            r.push_user_message("keyed")
            r.note_record(4)
            r.push_user_message("knows its record")
            r.turn_record_added("t-1", 7)
            r.begin_scope(task_id="sk-1", kind="skill")
            r.end_scope(task_id="sk-1", kind="skill")

        _in_turn(r, "t-1", work)
        (start,) = [d for d in self._events(r, "scope_start") if d["task_id"] == "sk-1"]
        assert start["hidx"] == 4 and "card" not in start

    def test_a_closed_scope_lends_nothing_after_its_card_is_bound(self):
        """닫힌 스코프는 더는 누구의 부모도 아니다 — 그 안의 열쇠 카드가 나중에 묶여도 그 스코프 몫의 서수가 남지 않는다."""
        r = WebRenderer()

        def work():
            r.begin_scope(task_id="sk-1", kind="skill")
            r.card_awaits_record("t-1")
            r.push_user_message("inside the skill")
            r.end_scope(task_id="sk-1", kind="skill")
            r.turn_record_added("t-1", 7)

        _in_turn(r, "t-1", work)
        (card,) = self._events(r, "user_message")
        assert card["task_id"] == "sk-1" and "card" in card
        assert "sk-1" not in r._container_card and "sk-1" not in r._container_hidx

    def test_a_closed_turn_forgets_the_scopes_of_its_waiting_cards(self, tmp_path):
        r = WebRenderer(session_dir=str(tmp_path))

        def work():
            r.card_awaits_record("t-1")
            r.push_user_message("x")
            r.begin_scope(task_id="sk-1", kind="skill")
            r.end_scope(task_id="sk-1", kind="skill")

        _in_turn(r, "t-1", work)
        r.turn_closed("t-1")
        r.turn_record_added("t-1", 9)
        assert self._events(r, "card_hidx") == []
        assert (r._scopes_awaiting, r._card_container, r._container_card) == (
            {},
            {},
            {},
        )
        replayed = [d for _ts, e, d in r._scope_replay_events() if e == "scope_start"]
        assert all("hidx" not in d and "card" not in d for d in replayed)

    def test_a_parallel_room_binds_every_card_to_a_record_of_its_turn(
        self, tmp_path, monkeypatch
    ):
        """부팅한 병렬 방 — A 의 모델 호출이 B 의 턴이 끝날 때까지 막혀 있다(B 의 레코드가 A 의 카드와 레코드 사이에
        든다). 레코드보다 먼저 그린 모든 카드(말풍선·최종 답)는 열쇠를 싣고, 그 열쇠는 그 카드의 턴의 레코드에 묶인다."""
        import json

        release_a, started_a = threading.Event(), threading.Event()
        seen: dict = {}

        def scenario(web):
            web.say("conn-a", "TASK-A", "ann")
            assert started_a.wait(_BOUND)
            web.say("conn-b", "TASK-B", "bob")
            _until(lambda: web.provider.called("conn-b"), "B calls the model")
            _until(lambda: len(web.server.main_input.post.turns()) == 1, "B closes")
            release_a.set()
            _until(lambda: web.server.main_input.post.turns() == (), "A closes")
            seen["cards"] = [
                d
                for name in ("user_message", "assistant_turn")
                for d in web.events(name)
                if "card" in d
            ]
            seen["bound"] = web.events("card_hidx")
            history = web.pump.deps.main.ctx.session_dir / "history.jsonl"
            seen["history"] = [
                json.loads(line) for line in history.read_text("utf-8").splitlines()
            ]

        _boot(
            tmp_path,
            monkeypatch,
            scenario,
            "--concurrency-contract",
            "parallel",
            scripts={"conn-a": [_held_until(release_a, started_a)]},
        )
        hidx_of = {k: b["hidx"] for b in seen["bound"] for k in b["cards"]}
        assert len(seen["cards"]) >= 4  # 두 말풍선과 두 최종 답
        for card in seen["cards"]:
            assert "hidx" not in card
            record = seen["history"][hidx_of[card["card"]]]
            assert record["origin_turn"] == card["turn_id"]


def _bare(value):
    """이벤트 값에서 시각(``ts``)을 뺀 것 — 두 세션의 이벤트를 통째로 견줄 때."""
    if isinstance(value, dict):
        return {k: _bare(v) for k, v in value.items() if k != "ts"}
    if isinstance(value, list):
        return [_bare(v) for v in value]
    return value


class TestASerialRoomIgnoresTheViewer:
    """직렬 방은 ``viewer`` 를 검사만 하고 버린다(`WebServer.viewer_in_effect`) — 클라이언트가 무엇을 보내든 직렬은
    예전과 같다: 사람은 접속이고, 이름은 접속마다(기억도 함께 바꾸기도 없다), 대기열 항목에 ``person`` 이 없다."""

    def _session(self, monkeypatch, viewer: str, *, parallel: bool = False) -> dict:
        """같은 브라우저의 두 탭이 스트림을 열고, 한 탭이 이름을 바꾸고, 두 탭이 한 마디씩 한다 — 스트림과 말 모두에
        ``viewer`` 를 싣거나(``viewer``) 싣지 않는다. 접속 id 와 기본 이름 뽑기는 고정한다."""
        import secrets

        ids = iter(f"c{i}" for i in range(1, 10))
        monkeypatch.setattr(secrets, "token_hex", lambda nbytes=None: next(ids))
        monkeypatch.setattr(web_hub_mod, "random", random.Random(16))
        monkeypatch.setattr(item_ids, "_last", 0)  # 새 세션 — 말의 id 가 u-1 부터
        server = WebServer(WebRenderer(), token=TOKEN, parallel=parallel)
        hub = server.renderer.hub
        conns: list = []

        async def one_event(
            conn, *, cursor=None
        ):  # 실제 스트림처럼 허브에 붙고, 끝없는 스트림 대신 한 이벤트로 끝난다
            conns.append(conn)
            hub.register(conn)
            yield {"event": "identity", "data": "{}"}

        server.stream_events = one_event
        client = _client(server)
        query = f"&viewer={viewer}" if viewer else ""
        for _tab in range(2):
            assert client.get(f"/api/stream?token={TOKEN}{query}").status_code == 200
        tab1, tab2 = conns
        renamed = client.post(
            f"/api/nickname?token={TOKEN}", json={"conn_id": tab1.id, "name": "ann"}
        )
        assert renamed.json() == {"ok": True}
        extra = {"viewer": viewer} if viewer else {}
        for conn, text in ((tab1, "from tab one"), (tab2, "from tab two")):
            said = client.post(
                f"/api/input?token={TOKEN}",
                json={"kind": "chat", "content": text, "conn_id": conn.id, **extra},
            )
            assert said.status_code == 200
        return {
            "events": _bare(list(hub.register(WebConnection(id="probe")))),
            "words": [
                (env.turn_owner, _bare(dict(env.payload)))
                for env in server.main_input.post.words(MAIN)
            ],
            "people": [hub.person_of(c.id) for c in conns],
            "names": [hub.nickname_for(c.id) for c in conns],
        }

    def test_a_viewer_changes_nothing_in_a_serial_room(self, monkeypatch):
        plain = self._session(monkeypatch, "")
        assert self._session(monkeypatch, "v1") == plain
        (queue,) = [d for e, d in plain["events"] if e == "queue"]
        roster = [d for e, d in plain["events"] if e == "viewers"][-1]
        assert [i["nickname"] for i in queue["pending"]] == ["ann", plain["names"][1]]
        assert plain["names"][1] != "ann"  # 다른 탭은 따라 바뀌지 않는다
        assert {v["id"]: v["name"] for v in roster["viewers"]}["c2"] == plain["names"][
            1
        ]
        assert plain["people"] == ["c1", "c2"]
        assert all("person" not in i for i in queue["pending"])

    def test_the_same_session_in_a_parallel_room_is_one_person(self, monkeypatch):
        """대조 — 병렬 방에서는 같은 요청이 한 사람(viewer)이 된다: 이름 하나, 말의 주인 하나."""
        seen = self._session(monkeypatch, "v1", parallel=True)
        assert seen["people"] == ["v1", "v1"] and seen["names"] == ["ann", "ann"]
        assert [owner for owner, _payload in seen["words"]] == ["v1", "v1"]

    @pytest.mark.parametrize(
        ("args", "parallel"),
        [((), False), (("--concurrency-contract", "parallel"), True)],
    )
    def test_the_room_is_parallel_from_the_start(
        self, tmp_path, monkeypatch, args, parallel
    ):
        """부팅한 ``web`` — 병렬 방의 서버는 지어질 때부터 병렬이다: 펌프의 턴 장부보다 먼저 붙은 스트림의 viewer 도
        효력이 있게(`WebServer.viewer_in_effect`). 직렬 방은 끝까지 직렬이다."""
        import agent_cli.web.server as server_mod

        built: list = []

        class _Spy(server_mod.WebServer):
            def __init__(self, *a, **k):
                super().__init__(*a, **k)
                built.append(self.parallel_turns)

        monkeypatch.setattr(server_mod, "WebServer", _Spy)
        web = _boot(tmp_path, monkeypatch, lambda web: None, *args)
        assert built == [parallel] and web.server.parallel_turns is parallel

    @pytest.mark.parametrize("parallel", [False, True])
    def test_a_bad_viewer_is_refused_in_every_room(self, parallel):
        server = WebServer(WebRenderer(), token=TOKEN, parallel=parallel)
        server.agent_registry = MagicMock()

        async def one_event(conn, *, cursor=None):
            yield {"event": "identity", "data": "{}"}

        server.stream_events = one_event
        client = _client(server)
        replies = [
            client.get(f"/api/stream?token={TOKEN}&viewer=system"),
            *(
                client.post(
                    f"/api/input?token={TOKEN}",
                    json={"kind": "chat", "content": content, "viewer": "t-9"},
                )
                for content in ("hello", "/approve c-1")
            ),
        ]
        assert [r.status_code for r in replies] == [400, 400, 400]
        assert all(r.json()["detail"].startswith("viewer ") for r in replies)
        assert server.main_input.snapshot() == []
        assert server.agent_registry.method_calls == []


# ── 펌프·창구 ─────────────────────────────────────────────────


class _EchoFails(FakeSurface):
    def echo(self, item):
        raise ValueError("echo failed")


class _ReportFails(_EchoFails):
    """알릴 길마저 망가진 표면 — 렌더러가 바로 망가진 것일 때."""

    def run_failed(self, exc):
        super().run_failed(exc)
        raise OSError("renderer down")


def _start_failure(monkeypatch, surface, *, own_chain: bool) -> RuntimeError:
    """스레드를 띄우지 못하는 턴 하나를 열어 펌프가 던진 것 — ``own_chain`` 이면 시작의 실패가 제 원인과 문맥을 갖는다."""

    class _NoThread(threading.Thread):
        def start(self):
            if not own_chain:
                raise RuntimeError("can't start new thread")
            try:
                raise OSError("out of threads")
            except OSError:
                raise RuntimeError("can't start new thread") from KeyError("limit")

    mi = MainInput()
    pump = _actor(mi, lambda start: None, surface=surface)
    monkeypatch.setattr(
        pump_mod,
        "threading",
        SimpleNamespace(
            Thread=_NoThread,
            Lock=threading.Lock,
            RLock=threading.RLock,
            Event=threading.Event,
        ),
    )
    with _pumping(pump, mi) as errors:
        mi.enqueue("conn-a", "A", origin_turn="")
        _until(lambda: errors, "the pump raises")
        assert mi.post.turns() == () and pump._stops == {}
    (raised,) = errors
    assert isinstance(raised, RuntimeError) and str(raised) == "can't start new thread"
    return raised


def _reported(surface) -> list[str]:
    return [str(c[1]) for c in surface.calls if c[0] == "run_failed"]


class TestTurnStartFailureKeepsItsCause:
    """턴 스레드를 띄우지 못했고 그 말풍선마저 실패했다 — 던지는 것은 시작의 실패 그대로(제 원인·문맥 그대로)이고, 말풍선의
    실패는 그 원인이라 하지 않는다: 표면의 오류 길로 알리고, 표면이 받지 않으면 비어 있는 문맥에 단다."""

    def test_the_surface_reports_the_echo_and_the_start_failure_keeps_its_chain(
        self, monkeypatch
    ):
        surface = _EchoFails(swallow_errors=True)
        raised = _start_failure(monkeypatch, surface, own_chain=True)
        assert _reported(surface) == ["echo failed"]
        assert isinstance(raised.__cause__, KeyError)
        assert isinstance(raised.__context__, OSError)

    def test_unreported_it_fills_the_empty_context_without_claiming_cause(
        self, monkeypatch
    ):
        surface = _EchoFails(swallow_errors=False)
        raised = _start_failure(monkeypatch, surface, own_chain=False)
        assert _reported(surface) == ["echo failed"]  # 물었으나 받지 않았다
        assert raised.__cause__ is None and not raised.__suppress_context__
        echo = raised.__context__
        assert isinstance(echo, ValueError) and str(echo) == "echo failed"
        assert echo.__context__ is None  # 서로를 가리키지 않는다

    def test_unreported_it_leaves_the_start_failures_own_chain_alone(self, monkeypatch):
        surface = _EchoFails(swallow_errors=False)
        raised = _start_failure(monkeypatch, surface, own_chain=True)
        assert isinstance(raised.__cause__, KeyError)
        assert isinstance(raised.__context__, OSError)

    @pytest.mark.parametrize("own_chain", [False, True])
    def test_a_report_that_fails_is_not_taken(self, monkeypatch, own_chain):
        """알리다 ``run_failed`` 가 던져도 던지는 것은 시작의 실패다 — 알림의 실패는 버리고, 받지 않은 것처럼 말풍선의 실패를
        비어 있는 문맥에 단다(제 사슬이 있으면 그대로)."""
        surface = _ReportFails()
        raised = _start_failure(monkeypatch, surface, own_chain=own_chain)
        assert _reported(surface) == ["echo failed"]
        if own_chain:
            assert isinstance(raised.__cause__, KeyError)
            assert isinstance(raised.__context__, OSError)
            assert str(raised.__context__) == "out of threads"
        else:
            assert raised.__cause__ is None and not raised.__suppress_context__
            echo = raised.__context__
            assert isinstance(echo, ValueError) and echo.__context__ is None


class TestATurnsScreenGoesWithIt:
    """턴이 어떻게 끝나든(턴 하나의 정지·런의 예외) 표면이 그 턴의 🔁·⏳ 띠를 거두고 레코드를 기다리던 카드의 열쇠를
    잊는다(`WebSurface.turn_ended` → `WebRenderer.turn_closed`)."""

    @pytest.mark.parametrize("ending", ["stop", "error"])
    def test_the_bands_and_waiting_cards_of_an_ended_turn_are_gone(self, ending):
        server, _turns = _parallel()
        r = server.renderer
        surface = WebSurface(
            renderer=r,
            server=server,
            ctx=None,
            binding=None,
            dispatch=lambda *a: False,
        )
        drawn = threading.Event()
        seen: dict = {}

        def run_main(start):
            tid = start.origin_turn
            r.stale_loop({"turns_without_new": 2})
            r.wait_in_place(True, [])
            r.card_awaits_record(tid)
            r.push_user_message("drawn before its record")
            seen["tid"] = tid
            seen["up"] = (
                r.hub.sticky_payload(f"stuck:{tid}"),
                r.hub.sticky_payload(f"waiting_in_place:{tid}"),
                list(r._cards_awaiting.get(tid, ())),
            )
            drawn.set()
            if ending == "error":
                raise RuntimeError("boom")
            _until(start.stop_event.is_set, "the turn's own stop")
            return ToolResult(False, error="stopped", stopped=True)

        mi = server.main_input
        pump = _actor(mi, run_main, surface=surface)
        with _pumping(pump, mi) as errors:
            server.enqueue("conn-a", "A")
            assert drawn.wait(_BOUND)
            if ending == "stop":
                assert server.stop_turn(seen["tid"], "ann")
            _until(lambda: mi.post.turns() == (), "the turn closes")
        assert errors == []
        tid = seen["tid"]
        assert all(seen["up"])  # 띠 둘과 기다리는 카드가 있었다
        assert r.hub.sticky_payload(f"stuck:{tid}") is None
        assert r.hub.sticky_payload(f"waiting_in_place:{tid}") is None
        assert tid not in r._cards_awaiting


class TestOpenedTurnsCounter:
    def test_the_office_counts_every_turn_it_opened(self):
        po = PostOffice()
        turns = TurnRegistry(po, MAIN, max_concurrent=1)
        assert po.turn_counts(MAIN) == (0, 0, 0)
        for i in range(3):
            po.deliver(
                envelope.words(
                    f"u-{i}",
                    "user:ann",
                    MAIN,
                    "hi",
                    turn_owner="user:ann",
                    origin_turn="",
                )
            )
            turn = turns.open_next(timeout=0)[0]
            assert po.turn_counts(MAIN) == (1, 0, i + 1)
            turns.close(turn.id)
            assert po.turn_counts(MAIN) == (0, 0, i + 1)  # 닫아도 줄지 않는다
        assert po.waiting_owners(MAIN) == ()

    def test_serial_has_no_counts_and_no_waiting_owners(self):
        po = PostOffice()
        po.deliver(envelope.words("u-1", "user:ann", MAIN, "hi", origin_turn=""))
        assert po.turn_counts(MAIN) is None and po.waiting_owners(MAIN) is None

    def test_a_new_turn_at_the_same_count_is_sent(self):
        """열린 턴 수가 1 → 1 이어도 새 턴이 열렸으면 ``worker_state`` 를 다시 낸다(같은 수만 거른다)."""
        r = WebRenderer()
        conn = WebConnection(id="v")
        r.hub.register(conn)
        r.turn_counts(1, 0, 1)
        r.turn_counts(1, 0, 1)  # 바뀐 것이 없다
        r.turn_counts(1, 0, 2)
        sent = _drain(conn)
        assert [d["opened_turns"] for e, d in sent if e == "worker_state"] == [1, 2]


# ── 화면: 이벤트의 턴·턴의 띠·잡 칩 ───────────────────────────────


def _drain(conn: WebConnection) -> list[tuple[str, dict]]:
    """그 접속의 큐에 지금까지 쌓인 라이브 이벤트."""
    out: list = []
    while not conn.queue.empty():
        out.append(conn.queue.get())
    return out


class _HeldLock:
    """렌더러 락 대역 — 지금 쥐여 있는지(``held``)를 안다."""

    def __init__(self):
        self.real = threading.Lock()
        self.held = False

    def __enter__(self):
        self.real.acquire()
        self.held = True
        return self

    def __exit__(self, *exc):
        self.held = False
        self.real.release()


class _WatchedBook(dict):
    """바뀔 때마다 ``(이름, 락을 쥐었나)`` 를 적는 장부."""

    def __init__(self, items, name: str, lock: _HeldLock, changes: list):
        super().__init__(items)
        self._name, self._lock, self._changes = name, lock, changes

    def _note(self):
        self._changes.append((self._name, self._lock.held))

    def __setitem__(self, key, value):
        self._note()
        super().__setitem__(key, value)

    def __delitem__(self, key):
        self._note()
        super().__delitem__(key)

    def pop(self, *args):
        self._note()
        return super().pop(*args)

    def setdefault(self, *args):
        self._note()
        return super().setdefault(*args)


def _in_turn(r: WebRenderer, turn_id: str, fn):
    """턴 스레드처럼 — 그 턴의 스코프를 열고 ``fn`` 을 부른 뒤 닫는다(한 스레드)."""
    out: list = []

    def go():
        r.begin_scope(task_id=turn_id, kind="turn", agent=f"main · {turn_id}")
        try:
            out.append(fn())
        finally:
            r.end_scope(task_id=turn_id, kind="turn")

    t = threading.Thread(target=go)
    t.start()
    t.join(_BOUND)
    assert not t.is_alive()
    return out[0] if out else None


class TestEventsCarryTheirTurn:
    def _all(self, r: WebRenderer) -> list[tuple[str, dict]]:
        return list(r.hub.register(WebConnection(id="probe")))

    def test_events_inside_a_turn_and_its_nested_scopes_carry_the_turn(self):
        r = WebRenderer()

        def work():
            r.push_user_message("[ann]: hi")
            r.begin_scope(task_id="sk-1", kind="skill", label="s", parent="t-7")
            r.push_user_message("inner")
            r.end_scope(task_id="sk-1", kind="skill")

        _in_turn(r, "t-7", work)
        stamped = [
            (e, d.get("turn_id"))
            for e, d in self._all(r)
            if e in ("user_message", "scope_start", "scope_end")
        ]
        assert stamped == [
            ("scope_start", "t-7"),
            ("user_message", "t-7"),
            ("scope_start", "t-7"),
            ("user_message", "t-7"),
            ("scope_end", "t-7"),
            ("scope_end", "t-7"),
        ]

    def test_serial_events_have_no_turn(self):
        r = WebRenderer()
        r.push_user_message("[ann]: hi")
        r.begin_scope(task_id="sk-1", kind="skill", label="s")
        r.push_user_message("inner")
        r.end_scope(task_id="sk-1", kind="skill")
        assert all("turn_id" not in d for _e, d in self._all(r))

    def test_an_event_that_names_its_turn_keeps_it(self):
        r = WebRenderer()
        _in_turn(r, "t-7", lambda: r._emit("x", {"turn_id": "t-1"}, persistent=True))
        (d,) = [d for e, d in self._all(r) if e == "x"]
        assert d["turn_id"] == "t-1"

    def test_the_rooms_stickies_carry_no_turn_live_or_replayed(self):
        """턴의 스레드가 세운 방의 스티키(``worker_state``·``queue``…)는 ``turn_id`` 를 싣지 않는다 — 라이브도 늦게 붙은
        뷰어의 스냅샷도. 턴의 슬롯(🔁 ``stuck:<턴>``)은 둘 다 싣는다."""
        r = WebRenderer()
        conn = WebConnection(id="live")
        r.hub.register(conn)

        def work():
            r.worker_busy()
            r.queue_state([])
            r.stale_loop({"turns_without_new": 2})

        _in_turn(r, "t-4", work)
        live = _drain(conn)
        late = list(r.hub.register(WebConnection(id="late")))
        for sent in (live, late):
            room = [d for e, d in sent if e in ("worker_state", "queue")]
            assert len(room) >= 2 and all("turn_id" not in d for d in room)
            assert [d["turn_id"] for e, d in sent if e == "stuck"] == ["t-4"]


class TestTurnBands:
    def test_a_turns_loop_draws_its_own_bands(self, tmp_path):
        r = WebRenderer(session_dir=str(tmp_path))
        conn = WebConnection(id="v")
        r.hub.register(conn)

        def work():
            r.stale_loop({"turns_without_new": 3, "since_turn": 2})
            r.wait_in_place(True, [{"id": "r-1", "from": "agent:a"}])
            return (
                r.hub.sticky_payload("stuck:t-1"),
                r.hub.sticky_payload("waiting_in_place:t-1"),
            )

        r.begin_scope(task_id="t-1", kind="turn")  # 다른 스레드의 스코프 — 상관없다
        stuck, waiting = _in_turn(r, "t-1", work)
        assert stuck == {"turns": 3, "since_turn": 2, "asking": False, "turn_id": "t-1"}
        assert waiting == {
            "waiting": True,
            "awaited": [{"id": "r-1", "from": "a"}],
            "turn_id": "t-1",
        }
        # 방의 띠·status.json 은 그대로다
        assert r.hub.sticky_payload("stuck") is None
        assert r.hub.sticky_payload("waiting_in_place") is None
        status = read_status_file(tmp_path)
        assert "stuck" not in status and "waiting" not in status
        # 턴이 닫히면 거둔다
        r.turn_closed("t-1")
        assert r.hub.sticky_payload("stuck:t-1") is None
        assert r.hub.sticky_payload("waiting_in_place:t-1") is None
        sent = []
        while not conn.queue.empty():
            sent.append(conn.queue.get())
        assert ("stuck", {"turns": 0, "turn_id": "t-1"}) in [
            (e, {k: v for k, v in d.items() if k in ("turns", "turn_id")})
            for e, d in sent
            if e == "stuck"
        ]
        assert any(
            e == "waiting_in_place"
            and d.get("waiting") is False
            and d.get("turn_id") == "t-1"
            for e, d in sent
        )
        r.turn_closed("t-1")  # 다시 닫아도 아무것도 내지 않는다
        assert conn.queue.empty()

    def test_a_turns_loop_clears_its_own_band(self):
        r = WebRenderer()

        def work():
            r.stale_loop({"turns_without_new": 2})
            r.stale_loop({"turns_without_new": 0})
            r.wait_in_place(True, [])
            r.wait_in_place(False, [])
            return r.hub.sticky_payload("stuck:t-2"), r.hub.sticky_payload(
                "waiting_in_place:t-2"
            )

        assert _in_turn(r, "t-2", work) == (None, None)

    def test_a_loop_nested_in_a_turn_draws_nothing(self):
        r = WebRenderer()

        def work():
            r.begin_scope(task_id="sk-1", kind="skill", parent="t-3")
            try:
                r.stale_loop({"turns_without_new": 2})
                r.wait_in_place(True, [])
            finally:
                r.end_scope(task_id="sk-1", kind="skill")

        _in_turn(r, "t-3", work)
        assert not [
            k for k, _ in r.hub.sticky_items() if k.startswith(("stuck", "waiting"))
        ]

    def test_serial_bands_are_the_rooms(self, tmp_path):
        r = WebRenderer(session_dir=str(tmp_path))
        r.stale_loop({"turns_without_new": 2, "since_turn": 1})
        assert r.hub.sticky_payload("stuck") == {
            "turns": 2,
            "since_turn": 1,
            "asking": False,
        }
        assert read_status_file(tmp_path)["stuck"]["turns"] == 2


class TestStalledStreamsOfTurns:
    """무진전 대기 줄 — 병렬 턴 안의 호출은 스코프마다 슬롯 하나라 함께 기다리는 호출이 서로의 줄을 거두지 않는다."""

    @staticmethod
    def _slots(r) -> dict:
        return dict(r.hub.sticky_items("stream_stall"))

    def test_each_waiting_call_has_its_own_line(self):
        r = WebRenderer()

        def work():
            r.stream_stall(kind="wait", elapsed_s=60, limit_s=600)
            r.begin_scope(task_id="sk-1", kind="skill")
            r.stream_stall(kind="wait", elapsed_s=30, limit_s=600)
            both = self._slots(r)
            r.stream_stall(kind="clear")
            r.end_scope(task_id="sk-1", kind="skill")
            return both, self._slots(r)

        r.stream_stall(kind="wait", elapsed_s=90, limit_s=600)  # 턴 밖의 호출
        both, after = _in_turn(r, "t-1", work)
        assert {k: (d["elapsed_s"], d.get("turn_id")) for k, d in both.items()} == {
            "stream_stall": (90, None),
            "stream_stall:t-1": (60, "t-1"),
            "stream_stall:sk-1": (30, "t-1"),
        }
        assert set(after) == {"stream_stall", "stream_stall:t-1"}
        assert "task_id" not in both["stream_stall"]  # 직렬의 모양 그대로다

    def test_a_closed_turn_takes_its_lines_with_it(self):
        """거두지 못하고 닫힌 턴 — 그 턴의 줄만 거둔다."""
        r = WebRenderer()
        for tid in ("t-1", "t-2"):
            _in_turn(
                r, tid, lambda: r.stream_stall(kind="wait", elapsed_s=60, limit_s=600)
            )
        conn = WebConnection(id="v")
        r.hub.register(conn)
        _drain(conn)
        r.turn_closed("t-1")
        assert set(self._slots(r)) == {"stream_stall:t-2"}
        ((name, cleared),) = _drain(conn)
        assert name == "stream_stall"
        assert (cleared["kind"], cleared["turn_id"], cleared["task_id"]) == (
            "clear",
            "t-1",
            "t-1",
        )


class TestJobChipLabels:
    def test_a_persons_job_carries_their_name(self, tmp_path):
        r = WebRenderer(session_dir=str(tmp_path))
        r.hub.register(WebConnection(id="c1", viewer="v1"))
        r.hub.set_nickname("c1", "ann")
        r.jobs_changed(
            {
                "count": 3,
                "list": [
                    {"id": 1, "pid": 11, "owner": "main:v1", "command": "make"},
                    {"id": 2, "pid": 12, "owner": "main", "command": "ls"},
                    {"id": 3, "pid": 13, "owner": "agt-4", "command": "pwd"},
                ],
            }
        )
        jobs = r.hub.sticky_payload("jobs")["list"]
        assert [j.get("owner_label") for j in jobs] == ["ann", None, None]
        summary = read_status_file(tmp_path)["jobs"]["list"]
        assert [j.get("owner_label") for j in summary] == ["ann", None, None]
        assert "owner_label" not in summary[1]

    def test_a_system_turns_job_says_system(self):
        r = WebRenderer()
        r.jobs_changed({"count": 1, "list": [{"id": 1, "owner": "main:system"}]})
        assert r.hub.sticky_payload("jobs")["list"][0]["owner_label"] == "system"

    @pytest.mark.parametrize(
        ("owner", "label"),
        [(SYSTEM, "system"), ("user", "user"), ("user:dj", "dj"), ("conn-x", "?")],
    )
    def test_person_labels(self, owner, label):
        assert WebRenderer().person_label(owner) == label
