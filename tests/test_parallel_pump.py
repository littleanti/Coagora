"""F7 `+pt.13` — 펌프의 병렬 actor (docs/parallel-turns/PORT_DESIGN.md F7).

`pump.TurnsActor` 가 main 상자의 턴을 상한까지 함께 연다(사용자 플래그는 아직 없다 — ``SessionSpec.parallel_turns``).
여기서 고정하는 것:

- 창구: 꺼낸 봉투와 집은 줄은 그 턴이 든다(``held_by``) — 런 끝(`end_run`)은 그 턴의 것만 닫고 비운다. 한가함은 턴별
  뜻이다(`idle_for` — 그 봉투를 받을 턴이 열려 있지 않은가; `next_turn` 이 열린 턴 없이 기다리는 동안).
- 빚: 질문 포트·장부가 런의 턴이 든 빚만 본다.
- 액터(대역): 앞 턴이 막혀도 다음 턴이 돈다(HOL 독립), 턴마다 자기 턴 id 와 정지(방의 정지에 묶인), 명령은 그 턴 안에서
  라우팅, 방의 정지는 모두를 멈춘다, 감사는 방이 조용해질 때 한 번, 예외는 표면이 정한다, 펌프는 돌던 턴을 기다린 뒤에
  돌아온다, 턴을 열거나 닫다 실패해도 턴과 정지 칸이 남지 않는다.
- 실제 조립(엔진·창구·레지스트리): 두 사람의 턴이 함께 돌고, 사람의 답은 물은 턴으로 가고, 런 도중 흡수한 명령·메일과
  `reply` 는 그 턴의 것이고, 멈춘 턴은 자기 빚에 정지 회신을 보내고, `/compact` 는 턴 안에서 마지막으로 끝난 루프의 요약기로
  돌고, 방의 정지는 두 턴을 멈춘다.

동시성은 Event 로만 겹치게 하고 모든 기다림에 시한이 있다(조건을 보는 기다림도 시한 안에서). 스레드는 `finally` 에서 닫는다.
"""

from __future__ import annotations

import io
import json
import re
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console

import agent_cli.pump as pump_mod
from agent_cli import item_ids, session_slots
from agent_cli.context.manager import ContextManager
from agent_cli.loop.ledger import Ledger
from agent_cli.main_input import CLOSED, MainInput
from agent_cli.post import envelope
from agent_cli.post.office import ConsistencyError, PostOffice
from agent_cli.providers.base import LLMResponse
from agent_cli.providers.capabilities import ModelCapabilities
from agent_cli.pump import ForeverPolicy, MainActor, PumpDeps, TurnsActor
from agent_cli.render import get_renderer, set_renderer
from agent_cli.render.minimal import MinimalRenderer
from agent_cli.runtime import (
    MainLoop,
    SessionSpec,
    build_session_owners,
    build_session_stores,
    teardown_session,
    wire_session,
)
from agent_cli.subagent import agent_stop
from agent_cli.subagent.agent_mail import envelope_of_main_mail
from agent_cli.subagent.agent_stop import LinkedStop
from agent_cli.tools.result import ToolResult
from agent_cli.turns import TurnRegistry
from tests.binding_support import make_binding
from tests.pump_support import FakeRegistry, FakeSurface
from tests.test_agents_live import make_registry

#: 모든 기다림의 시한(초) — 넘으면 테스트가 실패한다(매달리지 않는다)
_BOUND = 20

ALICE, BOB = "user:alice", "user:bob"
AGENT = "agent:a"


def _until(pred, what: str) -> None:
    """``pred`` 가 참이 될 때까지 — 시한을 넘으면 실패."""
    end = time.monotonic() + _BOUND
    while not pred():
        if time.monotonic() > end:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(0.005)


def _say(po: PostOffice, eid: str, owner: str) -> None:
    po.deliver(
        envelope.words(
            eid, owner, "main", f"words {eid}", turn_owner=owner, origin_turn=""
        )
    )


def _open_turn(turns: TurnRegistry):
    got = turns.open_next(timeout=0)
    assert got is not None
    return got[0]


# ── 창구: 턴이 든 것 ────────────────────────────────────────────


class _WaitSeen(threading.Condition):
    """누가 `wait` 에 들어가면 ``entered`` 를 세운다 — 기다림에 든 뒤에 무엇을 하는 순서를 잠이 아니라 이것으로 고정한다."""

    def __init__(self):
        super().__init__()
        self.entered = threading.Event()

    def wait(self, timeout=None):
        self.entered.set()
        return super().wait(timeout)


class TestPostHeldByTurn:
    def test_end_run_closes_and_empties_only_that_turns_rows(self):
        po = PostOffice()
        turns = TurnRegistry(po, "main", max_concurrent=2)
        _say(po, "u-1", ALICE)
        _say(po, "u-2", BOB)
        a, b = _open_turn(turns), _open_turn(turns)
        # 엔진이 런의 첫 말에 적는 사람 줄(턴이 든다)과, A 의 턴 앞으로 온 에이전트의 요청(A 가 흡수해 든다)
        po.open_human("u-1", ALICE, "main", "words u-1", held_by=a.id)
        po.open_human("u-2", BOB, "main", "words u-2", held_by=b.id)
        po.deliver(
            replace(envelope.request("r-3", AGENT, "main", "help?"), origin_turn=a.id)
        )
        assert [e.id for e in po.absorb("main", origin_turn=b.id)] == []
        assert [e.id for e in po.absorb("main", origin_turn=a.id)] == ["r-3"]
        assert [(t, e.id) for t, e in po._box("main").held()] == [(a.id, "r-3")]
        assert {r.rid: r.held_by for r in po.owed_by("main", origin_turn=a.id)} == {
            "r-3": a.id
        }
        assert po.owed_by("main", origin_turn=b.id) == ()
        po.check_consistency()

        po.end_run("main", run_id="run-b", outcome="done", origin_turn=b.id)
        assert po.row("u-2") is None  # B 의 줄은 닫혀 버려졌다
        assert po.row("u-1").state == "picked" and po.row("r-3").state == "picked"
        assert [e.id for e in po._box("main").taken()] == [
            "r-3"
        ]  # A 가 든 봉투는 그대로
        po.check_consistency()

        po.end_run("main", run_id="run-a", outcome="done", origin_turn=a.id)
        assert po.row("u-1") is None and po.row("r-3") is None
        assert po._box("main").taken() == ()
        po.check_consistency()

    def test_a_turns_run_end_keeps_what_another_turn_paid(self):
        """런 안에서 갚아 남겨 둔 줄("이미 회신했다" 가 읽는다)도 그 턴의 것이다 — 다른 턴의 런 끝이 버리지 않는다."""
        po = PostOffice()
        turns = TurnRegistry(po, "main", max_concurrent=2)
        _say(po, "u-1", ALICE)
        _say(po, "u-2", BOB)
        a, b = _open_turn(turns), _open_turn(turns)
        po.owe("r-1", "main", AGENT, "for b", held_by=b.id)
        po.pay_unsent("main", "r-1", run_id="run-b")
        po.end_run("main", run_id="run-a", outcome="done", origin_turn=a.id)
        assert po.row("r-1").state == "closed"  # B 의 런은 아직 돈다
        po.end_run("main", run_id="run-b", outcome="done", origin_turn=b.id)
        assert po.row("r-1") is None
        po.check_consistency()

    def test_a_taken_envelope_and_its_row_must_name_the_same_turn(self):
        po = PostOffice()
        po.deliver(envelope.request("r-1", AGENT, "main", "help?"))
        po._box("main").take_all(held_by="t-9")
        po._book.pick("r-1")  # 줄은 턴 없이 집혔다 — 봉투는 t-9 가 든다
        with pytest.raises(ConsistencyError, match="held by turn 't-9'"):
            po.check_consistency()


class TestIdleIsPerTurn:
    def test_an_envelope_is_idle_when_no_open_turn_would_take_it(self):
        po = PostOffice()
        turns = TurnRegistry(po, "main", max_concurrent=2)
        _say(po, "u-1", ALICE)
        _open_turn(turns)  # 앨리스의 턴
        _say(po, "u-2", ALICE)  # 앨리스의 턴이 흡수할 말
        _say(po, "u-3", BOB)  # 새 턴을 열 말
        assert po.idle_for("main", "u-2") is False
        assert po.idle_for("main", "u-3") is True
        assert po.idle_for("main", "u-9") is False  # 줄에 없다

    def test_without_turns_it_is_the_boxs_idleness(self):
        cv = _WaitSeen()
        po = PostOffice(cv)
        # 깨우지 않는 봉투 — 턴을 열지 않고 줄에 남는다
        po.deliver(envelope.reply("n-1", AGENT, "main", "fyi", re="r-0", wakes=False))
        assert po.idle_for("main", "n-1") is False  # 기다리는 이가 없다
        turns = TurnRegistry(po, "main", max_concurrent=1)
        waiter = threading.Thread(target=lambda: turns.open_next(timeout=_BOUND))
        try:
            waiter.start()
            assert cv.entered.wait(_BOUND)
            assert po.idle("main") and po.idle_for("main", "n-1") is True
        finally:
            po.close("main")
            waiter.join(_BOUND)
        assert not waiter.is_alive()

    def test_next_turn_is_idle_only_while_no_turn_is_open(self):
        cv = _WaitSeen()
        po = PostOffice(cv)
        turns = TurnRegistry(po, "main", max_concurrent=2)
        _say(po, "u-1", ALICE)
        a = _open_turn(turns)
        assert po.idle("main") is False
        got: list = []
        cv.entered.clear()
        waiter = threading.Thread(
            target=lambda: got.append(turns.open_next(timeout=_BOUND))
        )
        try:
            waiter.start()
            assert cv.entered.wait(_BOUND)
            assert po.idle("main") is False  # 앨리스의 턴이 돈다 — 한가하지 않다
            turns.close(a.id)
            assert po.idle("main") is True  # 기다리는 중에 마지막 턴이 닫혔다
            _say(po, "u-2", BOB)
            waiter.join(_BOUND)
            assert not waiter.is_alive()
        finally:
            po.close("main")
            waiter.join(_BOUND)
        assert got[0][0].owner == BOB
        assert po.idle("main") is False  # 턴을 열며 내렸다


class TestOpeningATurn:
    def test_opening_a_turn_tells_the_queue_it_changed(self):
        """턴이 사람의 말을 꺼내면 대기열(웹의 입력창 위 줄)이 바뀐다 — 직렬의 `wait_to_open` 과 같이 알린다."""
        seen: list = []
        mi = MainInput(on_change=lambda: seen.append(len(mi.post.words("main"))))
        turns = TurnRegistry(mi.post, "main", max_concurrent=2)
        assert mi.wait_to_open_turn(turns, timeout=0) is None
        mi.enqueue("conn-a", "hi", origin_turn="")
        turn, item = mi.wait_to_open_turn(turns, timeout=0)
        assert turn.owner == "conn-a" and item["message"]["text"] == "hi"
        assert seen == [1, 0]  # 넣을 때, 그리고 턴이 꺼낼 때
        mi.close()
        assert mi.wait_to_open_turn(turns, timeout=0) is CLOSED
        assert seen[:2] == [1, 0]


class TestDebtsArePerTurn:
    @pytest.fixture
    def reg(self, tmp_path):
        r = make_registry(tmp_path)
        session_slots.set_agent_registry(r)
        try:
            yield r
        finally:
            session_slots.set_agent_registry(None)
            r.shutdown_all()

    def _turn(self, reg, owner: str, eid: str):
        _say(reg._post, eid, owner)
        turn, _ = reg._post.next_turn(
            "main",
            timeout=0,
            limit=4,
            new_id=lambda: item_ids.next_id(item_ids.TURN),
        )
        return turn

    def test_the_port_and_the_ledger_see_only_the_runs_turn(self, reg):
        a = self._turn(reg, ALICE, "u-a1")
        b = self._turn(reg, BOB, "u-b1")
        da = reg.note_owes("main", "agent:x", "for a", origin_turn=a.id)
        db = reg.note_owes("main", "agent:y", "for b", origin_turn=b.id)
        port = reg.question_port(None)
        assert [d["id"] for d in port.debts(origin_turn=a.id)] == [da.id]
        assert [d["id"] for d in port.debts(origin_turn=b.id)] == [db.id]
        assert port.debts(origin_turn="") == []
        # 다른 턴의 빚은 갚을 수 없다 — 그 턴의 빚 목록에 없다
        assert port.reply("done", id=db.id, origin_turn=a.id) != ""
        assert [d.id for d in reg.reply_debts("main", origin_turn=b.id)] == [db.id]
        led = Ledger()
        led.bind_questions(port, origin_turn=b.id)
        assert [d["id"] for d in led.debts()] == [db.id]

    def test_a_debt_another_turn_paid_is_not_this_turns(self, reg):
        """갚은 빚도 그 턴의 것이다 — 다른 턴에게 그 id 는 "이미 갚음" 이 아니라 자기 빚이 아닌 id 다."""
        a = self._turn(reg, ALICE, "u-a1")
        b = self._turn(reg, BOB, "u-b1")
        da = reg.note_owes("main", "agent:x", "for a", origin_turn=a.id)
        db = reg.note_owes("main", "agent:y", "for b", origin_turn=b.id)
        port = reg.question_port(None)
        port.reply("done", id=db.id, origin_turn=b.id)
        assert port.reply("again", id=db.id, origin_turn=b.id).startswith(
            "not delivered"
        )  # b 에게는 그 줄로 말한다
        assert port.reply("again", id=db.id, origin_turn=a.id).startswith(
            f'no unpaid request "{db.id}" — you owe: [{da.id}]'
        )

    def test_a_turns_run_end_settles_only_the_debts_it_holds(self, reg):
        a = self._turn(reg, ALICE, "u-a1")
        b = self._turn(reg, BOB, "u-b1")
        reg.note_owes("main", "agent:x", "for a", origin_turn=a.id)
        db = reg.note_owes("main", "agent:y", "for b", origin_turn=b.id)
        reg.run_ended("main", [], origin_turn=a.id)
        assert reg._post.owed_by("main", origin_turn=a.id) == ()
        assert [r.rid for r in reg._post.owed_by("main", origin_turn=b.id)] == [db.id]
        reg.run_ended("main", [], stopped=True, origin_turn=b.id)
        assert reg._post.owed_by("main", origin_turn=b.id) == ()
        reg._post.check_consistency()

    def test_mail_to_main_is_idle_when_no_open_turn_takes_it(self, reg):
        """메일 배달의 한가함(`on_reply` 의 ``idle_at_delivery`` — CLI 대기 줄)은 그 메일을 받을 턴이 열려 있지 않은가다.
        앨리스의 턴이 도는 동안 상자는 한가하지 않지만, 시스템의 통지는 어느 열린 턴에도 가지 않는다 — 새 턴을 연다."""
        seen: list = []
        reg.on_reply = lambda reply, *, idle_at_delivery: seen.append(idle_at_delivery)
        self._turn(reg, ALICE, "u-a1")
        assert reg._post.idle("main") is False
        reg.message_to_main("x", "fyi", notice=True)
        assert seen == [True]

    def test_a_stopped_turn_answers_only_the_debts_it_holds(self):
        asked: list = []
        registry = SimpleNamespace(
            reply_debts=lambda addr, *, origin_turn: (
                asked.append((addr, origin_turn)) or []
            ),
        )
        assert (
            agent_stop.answer_main_debts(registry, [], origin_turn="t-2", wakes=True)
            == 0
        )
        assert asked == [("main", "t-2")]


# ── 액터 (대역) ─────────────────────────────────────────────────


class _Registry(FakeRegistry):
    """런 끝 정리가 부른 턴들을 적는다."""

    def __init__(self):
        super().__init__()
        self.turns: list[str] = []
        self.stopped: list[str] = []

    def run_ended(self, owner, activity, *, stopped=False, origin_turn, **meta):
        self.turns.append(origin_turn)
        return super().run_ended(
            owner, activity, stopped=stopped, origin_turn=origin_turn, **meta
        )

    def answer_main_debts_as_stopped(self, records, *, origin_turn, stop):
        self.stopped.append(origin_turn)


def _actor(main_input, run_main, *, surface=None, registry=None, auditor=None):
    return TurnsActor(
        PumpDeps(
            main_input=main_input,
            agent_registry=registry if registry is not None else _Registry(),
            main=SimpleNamespace(start=MainLoop.start, run=run_main),
            surface=surface if surface is not None else FakeSurface(),
            auditor=auditor,
            policy=ForeverPolicy(),
        ),
        max_concurrent=2,
    )


@contextmanager
def _pumping(pump, main_input):
    """펌프를 스레드로 — 나오면 main 상자를 닫고 펌프가 끝나기를 기다린다. 펌프가 던진 것을 담는다."""
    errors: list = []

    def go():
        try:
            pump.run()
        except BaseException as exc:
            errors.append(exc)

    t = threading.Thread(target=go, daemon=True, name="pump")
    t.start()
    try:
        yield errors
    finally:
        main_input.close()
        t.join(_BOUND)
        assert not t.is_alive()


def _ended_on(surface) -> list:
    """표면에 런 끝이 온 차례(런의 산출물)."""
    return [c[1].output for c in surface.calls if c[0] == "run_ended"]


def _starts_by_query(starts):
    return {s.query: s for s in starts}


class TestTurnsActor:
    def test_the_next_turn_runs_while_the_first_is_blocked(self):
        """HOL 독립 — A 의 런이 막혀 있는 동안 B 의 런이 시작해 끝난다. 턴마다 자기 id 와 정지(방의 정지에 묶인)."""
        a_in, release_a, b_done = (
            threading.Event(),
            threading.Event(),
            threading.Event(),
        )
        starts: list = []

        def run_main(start):
            starts.append(start)
            if start.query == "A":
                a_in.set()
                assert release_a.wait(_BOUND)
            else:
                b_done.set()
            return ToolResult(True, output=start.query)

        mi, surface, reg = MainInput(), FakeSurface(), _Registry()
        pump = _actor(mi, run_main, surface=surface, registry=reg)
        with _pumping(pump, mi) as errors:
            mi.enqueue("conn-a", "A", origin_turn="")
            assert a_in.wait(_BOUND)
            mi.enqueue("conn-b", "B", origin_turn="")
            assert b_done.wait(_BOUND)
            # 표면의 런 끝은 레지스트리의 런 끝 뒤, B 의 스레드에서 — 표면의 순서는 표면에서 기다린다
            _until(lambda: _ended_on(surface) == ["B"], "B settles")
            assert len(reg.turns) == 1
            assert not release_a.is_set()  # A 는 아직 막혀 있다
            release_a.set()
            _until(lambda: len(reg.turns) == 2, "A settles")
            _until(lambda: mi.post.turns() == (), "turns close")
            _until(lambda: surface.calls[-1] == ("idle",), "the room goes quiet")
        assert errors == []
        by = _starts_by_query(starts)
        a, b = by["A"], by["B"]
        assert a.origin_turn.startswith("t-") and b.origin_turn.startswith("t-")
        assert a.origin_turn != b.origin_turn
        assert reg.turns == [b.origin_turn, a.origin_turn]
        assert isinstance(a.stop_event, LinkedStop) and a.stop_event is not b.stop_event
        signals = [c[0] for c in surface.calls if c[0] in ("idle", "busy")]
        assert signals == ["idle", "busy", "busy", "idle"]
        assert _ended_on(surface) == ["B", "A"]
        # 직렬과 같이 바쁨이 말풍선보다 먼저
        opening = [c for c in surface.calls if c[0] in ("busy", "echo")]
        assert opening == [("busy",), ("echo", "A"), ("busy",), ("echo", "B")]

    def test_the_pump_waits_for_its_turns_before_it_returns(self):
        """main 상자가 닫혀 펌프의 루프가 끝나도 `run` 은 돌던 턴의 스레드가 끝나기를 기다린다. 턴은 펌프가 그
        스레드를 기다리기 시작할 때(``join``) 풀어 준다 — 기다리지 않으면 풀리지 않는다."""
        a_in, release = threading.Event(), threading.Event()

        def run_main(start):
            a_in.set()
            assert release.wait(_BOUND)
            return ToolResult(True)

        mi, reg = MainInput(), _Registry()
        pump = _actor(mi, run_main, registry=reg)
        thread = None
        with _pumping(pump, mi) as errors:
            mi.enqueue("conn-a", "A", origin_turn="")
            assert a_in.wait(_BOUND)
            _until(lambda: pump._threads, "the pump keeps the turn's thread")
            (thread,) = pump._threads
            real_join = thread.join

            def join(timeout=None):
                release.set()  # 펌프가 기다리기 시작했다 — 턴을 끝낸다
                return real_join(timeout)

            thread.join = join
            mi.close()
            _until(lambda: errors or reg.turns, "the pump returns")
            joined = release.is_set()
            release.set()
        thread.join(_BOUND)
        assert errors == [] and joined
        assert not thread.is_alive() and len(reg.turns) == 1

    def test_a_turn_that_fails_to_open_closes_the_room_and_waits_for_the_others(
        self,
    ):
        """턴을 열다 실패하면(말풍선) 방을 닫고 — 돌던 턴은 방의 정지로 끝난다 — 열다 만 턴을 닫고, 돌던 턴이 끝나기를
        기다린 뒤 다시 던진다."""
        a_in = threading.Event()
        starts: list = []

        def run_main(start):
            starts.append(start)
            a_in.set()
            _until(start.stop_event.is_set, "the room closes")
            return ToolResult(False, error="stopped", stopped=True)

        class _EchoFails(FakeSurface):
            def echo(self, item):
                if item.get("text") == "B":
                    raise RuntimeError("echo failed")
                super().echo(item)

        mi, reg = MainInput(), _Registry()
        pump = _actor(mi, run_main, surface=_EchoFails(), registry=reg)
        with _pumping(pump, mi) as errors:
            mi.enqueue("conn-a", "A", origin_turn="")
            assert a_in.wait(_BOUND)
            mi.enqueue("conn-b", "B", origin_turn="")
            _until(lambda: errors, "the pump raises")
            # 펌프가 던졌을 때는 이미 — 방이 닫혔고, 두 턴이 닫혔고, 돌던 스레드가 끝났다
            assert mi.closed() and mi.post.turns() == () and pump._stops == {}
            assert not any(t.is_alive() for t in pump._threads)
        assert [str(e) for e in errors] == ["echo failed"]
        assert reg.stopped == [starts[0].origin_turn]

    def test_a_failure_while_a_turn_closes_is_the_rooms_failure(self):
        """턴을 닫다 실패해도(마지막 턴의 한가함) 그 턴의 정지 칸은 비고, 그 예외는 턴의 실패다 — 방을 닫고 펌프가
        다시 던진다."""

        class _IdleFails(FakeSurface):
            def idle(self):
                super().idle()
                if threading.current_thread().name.startswith("main-"):
                    raise RuntimeError("idle failed")

        mi = MainInput()
        pump = _actor(mi, lambda s: ToolResult(True), surface=_IdleFails())
        with _pumping(pump, mi) as errors:
            mi.enqueue("conn-a", "A", origin_turn="")
            _until(lambda: errors, "the pump raises")
            assert pump._stops == {} and mi.post.turns() == () and mi.closed()
        assert [str(e) for e in errors] == ["idle failed"]

    def test_the_first_failure_is_the_one_raised(self, monkeypatch):
        """턴의 실패가 둘이면(런이 던졌고 — 표면이 삼키지 않는다 — 창구도 그 턴을 닫지 못했다) 펌프는 처음 것을 던진다."""

        def run_main(start):
            raise RuntimeError("run failed")

        mi = MainInput()
        pump = _actor(mi, run_main, surface=FakeSurface(swallow_errors=False))

        def close(turn_id):
            raise RuntimeError("close failed")

        monkeypatch.setattr(pump._turns, "close", close)
        with _pumping(pump, mi) as errors:
            mi.enqueue("conn-a", "A", origin_turn="")
            _until(lambda: errors, "the pump raises")
        assert [str(e) for e in errors] == ["run failed"]

    def test_a_turn_that_fails_before_its_stop_still_quiets_the_room(self):
        """바쁨을 알리다 실패한 턴은 정지 칸을 짓기 전이다 — 그 턴을 닫아도(칸이 없다) 방은 조용해진다: 방의 정지를
        풀고 한가함을 알린 뒤 펌프가 그 실패를 던진다."""

        class _BusyFails(FakeSurface):
            def busy(self):
                raise RuntimeError("busy failed")

        surface, mi = _BusyFails(), MainInput()
        pump = _actor(mi, lambda s: ToolResult(True), surface=surface)
        with _pumping(pump, mi) as errors:
            mi.enqueue("conn-a", "A", origin_turn="")
            _until(lambda: errors, "the pump raises")
            assert mi.closed() and mi.post.turns() == () and pump._stops == {}
        assert [str(e) for e in errors] == ["busy failed"]
        assert surface.calls == [("idle",), ("bind_stop", False), ("idle",)]

    def test_a_turn_that_cannot_be_closed_still_leaves_its_stop(self, monkeypatch):
        """창구가 턴을 닫지 못해도 액터는 그 턴의 정지 칸을 비우고(방이 조용해진다) 그 예외를 방의 실패로 던진다."""
        mi = MainInput()
        pump = _actor(mi, lambda s: ToolResult(True))

        def close(turn_id):
            raise RuntimeError("close failed")

        monkeypatch.setattr(pump._turns, "close", close)
        with _pumping(pump, mi) as errors:
            mi.enqueue("conn-a", "A", origin_turn="")
            _until(lambda: errors, "the pump raises")
            assert pump._stops == {} and mi.closed()
        assert [str(e) for e in errors] == ["close failed"]

    def test_a_command_is_routed_inside_its_turn(self):
        ran: list = []
        surface = FakeSurface(routed={"/x"})
        mi = MainInput(is_command=lambda t: t.startswith("/"))
        reg = _Registry()
        pump = _actor(
            mi,
            lambda s: ran.append(s) or ToolResult(True),
            surface=surface,
            registry=reg,
        )
        with _pumping(pump, mi) as errors:
            mi.enqueue("conn-a", "/x", origin_turn="")
            _until(lambda: len(surface.routes) == 1, "the command is routed")
            _until(lambda: mi.post.turns() == (), "its turn closes")
            # 실행이 받지 않은 명령은 사람의 말로 그 턴의 런을 연다
            mi.enqueue("conn-a", "/y", origin_turn="")
            _until(lambda: len(ran) == 1, "the declined command runs as words")
        assert errors == []
        (text, stop, turn), declined = surface.routes[0], surface.routes[1]
        assert text == "/x" and turn.startswith("t-") and isinstance(stop, LinkedStop)
        assert declined[0] == "/y" and ran[0].origin_turn == declined[2] != turn
        assert ran[0].query == "/y" and reg.turns == [declined[2]]

    def test_a_command_that_fails_is_the_surfaces_call(self):
        surface = FakeSurface(fail_on_route={"/boom"}, swallow_errors=True)
        mi = MainInput(is_command=lambda t: t.startswith("/"))
        pump = _actor(mi, lambda s: ToolResult(True), surface=surface)
        with _pumping(pump, mi) as errors:
            mi.enqueue("conn-a", "/boom", origin_turn="")
            _until(lambda: any(c[0] == "run_failed" for c in surface.calls), "fails")
            _until(lambda: mi.post.turns() == (), "its turn closes")
        assert errors == []

        surface = FakeSurface(fail_on_route={"/boom"})
        mi = MainInput(is_command=lambda t: t.startswith("/"))
        pump = _actor(mi, lambda s: ToolResult(True), surface=surface)
        with _pumping(pump, mi) as errors:
            mi.enqueue("conn-a", "/boom", origin_turn="")
            _until(lambda: mi.closed(), "the room closes")
        assert [str(e) for e in errors] == ["route failed: /boom"]

    def test_a_mid_run_command_gets_its_turns_stop(self):
        inside, release = threading.Event(), threading.Event()
        starts: list = []

        def run_main(start):
            starts.append(start)
            inside.set()
            assert release.wait(_BOUND)
            return ToolResult(True)

        surface = FakeSurface(routed={"/x"})
        mi = MainInput()
        pump = _actor(mi, run_main, surface=surface)
        with _pumping(pump, mi) as errors:
            mi.enqueue("conn-a", "A", origin_turn="")
            assert inside.wait(_BOUND)
            (start,) = starts
            assert pump.route("/x", None, start.origin_turn) is True
            assert pump.route("/x", None, "t-unknown") is True
            room = surface.bound_stop()
            release.set()
            _until(lambda: mi.post.turns() == (), "the turn closes")
        assert errors == []
        assert surface.routes == [
            ("/x", start.stop_event, start.origin_turn),
            ("/x", room, "t-unknown"),
        ]

    def test_the_rooms_stop_stops_every_turn_and_the_next_turn_starts_fresh(self):
        starts: list = []
        both = threading.Barrier(3, timeout=_BOUND)

        fresh: list = []

        def run_main(start):
            starts.append(start)
            if start.query == "C":
                fresh.append(not start.stop_event.is_set())
                return ToolResult(True, output="C")
            both.wait()
            _until(start.stop_event.is_set, "the stop")
            return ToolResult(False, error="stopped", stopped=True)

        surface, reg = FakeSurface(), _Registry()
        mi = MainInput()
        pump = _actor(mi, run_main, surface=surface, registry=reg)
        with _pumping(pump, mi) as errors:
            mi.enqueue("conn-a", "A", origin_turn="")
            mi.enqueue("conn-b", "B", origin_turn="")
            both.wait()
            room = surface.bound_stop()
            room.set()  # ■ — 방의 정지
            _until(lambda: len(reg.stopped) == 2, "both turns stop")
            _until(lambda: mi.post.turns() == (), "both turns close")
            mi.enqueue("conn-c", "C", origin_turn="")
            _until(lambda: len(reg.turns) == 3, "C settles")
        assert errors == []
        by = _starts_by_query(starts)
        assert sorted(reg.stopped) == sorted([by["A"].origin_turn, by["B"].origin_turn])
        assert fresh == [True]  # 선 방의 정지는 새 턴에 물려주지 않는다
        assert surface.stop_events[-1] is None  # 방이 조용하면 핸들을 푼다

    def test_a_turn_opened_while_a_stopped_turn_winds_down_starts_fresh(self):
        """■ 뒤에 온 말은 새 일이다 — 멈춘 턴이 아직 정리하는 중에 연 턴도 선 방의 정지를 물려받지 않는다."""
        a_stopped, release_a, c_ran = (
            threading.Event(),
            threading.Event(),
            threading.Event(),
        )
        starts: list = []
        fresh: list = []

        def run_main(start):
            starts.append(start)
            if start.query == "C":
                fresh.append(not start.stop_event.is_set())
                c_ran.set()
                return ToolResult(True, output="C")
            _until(start.stop_event.is_set, "the stop")
            a_stopped.set()
            assert release_a.wait(_BOUND)
            return ToolResult(False, error="stopped", stopped=True)

        surface, reg = FakeSurface(), _Registry()
        mi = MainInput()
        pump = _actor(mi, run_main, surface=surface, registry=reg)
        with _pumping(pump, mi) as errors:
            mi.enqueue("conn-a", "A", origin_turn="")
            _until(lambda: len(starts) == 1, "A runs")
            room = surface.bound_stop()
            room.set()  # ■
            assert a_stopped.wait(_BOUND)
            mi.enqueue("conn-c", "C", origin_turn="")
            assert c_ran.wait(_BOUND)
            assert surface.bound_stop() is not room  # 다음 ■ 는 C 를 멈춘다
            release_a.set()
            _until(lambda: mi.post.turns() == (), "both turns close")
        assert errors == []
        assert fresh == [True]
        assert reg.stopped == [starts[0].origin_turn]

    def test_the_room_is_audited_once_it_goes_quiet(self):
        audits: list = []
        auditor = SimpleNamespace(runs_ended=lambda results: audits.append(results))
        a_in, release_a = threading.Event(), threading.Event()

        def run_main(start):
            if start.query == "A":
                a_in.set()
                assert release_a.wait(_BOUND)
            return ToolResult(True, output=start.query, human_requests=("u-1",))

        surface, reg = FakeSurface(routed={"/x"}), _Registry()
        mi = MainInput(is_command=lambda t: t.startswith("/"))
        pump = _actor(mi, run_main, surface=surface, registry=reg, auditor=auditor)
        with _pumping(pump, mi) as errors:
            mi.enqueue("conn-a", "A", origin_turn="")
            assert a_in.wait(_BOUND)
            mi.enqueue("conn-b", "B", origin_turn="")
            # 감사 몫은 레지스트리의 런 끝 뒤, 표면의 런 끝 앞(B 의 스레드) — 표면에서 기다린다
            _until(lambda: _ended_on(surface) == ["B"], "B settles")
            assert audits == []  # A 가 아직 돈다 — 기록이 끼어 쌓이는 중
            release_a.set()
            _until(lambda: len(audits) == 1, "the quiet audit")
            mi.enqueue("conn-c", "/x", origin_turn="")  # 런이 없는 턴은 감사하지 않는다
            _until(lambda: len(surface.routes) == 1, "the command")
            _until(lambda: mi.post.turns() == (), "its turn closes")
        assert errors == []
        assert [[r.output for r in batch] for batch in audits] == [["B", "A"]]

    def test_a_failing_audit_is_the_surfaces_call(self):
        def boom(results):
            raise RuntimeError("audit failed")

        surface = FakeSurface(swallow_errors=True)
        mi = MainInput()
        pump = _actor(
            mi,
            lambda s: ToolResult(True),
            surface=surface,
            auditor=SimpleNamespace(runs_ended=boom),
        )
        with _pumping(pump, mi) as errors:
            mi.enqueue("conn-a", "A", origin_turn="")
            _until(
                lambda: (
                    any(c[0] == "run_failed" for c in surface.calls)
                    and surface.calls[-1] == ("idle",)
                ),
                "quiet after the audit",
            )
        assert errors == []
        assert [str(c[1]) for c in surface.calls if c[0] == "run_failed"] == [
            "audit failed"
        ]

        surface = FakeSurface()
        mi = MainInput()
        pump = _actor(
            mi,
            lambda s: ToolResult(True),
            surface=surface,
            auditor=SimpleNamespace(runs_ended=boom),
        )
        with _pumping(pump, mi) as errors:
            mi.enqueue("conn-a", "A", origin_turn="")
            _until(mi.closed, "the room closes")
        assert [str(e) for e in errors] == ["audit failed"]

    def test_a_swallowed_crash_is_settled_in_its_turn(self):
        def run_main(start):
            raise RuntimeError("boom")

        surface, reg = FakeSurface(swallow_errors=True), _Registry()
        mi = MainInput()
        pump = _actor(mi, run_main, surface=surface, registry=reg)
        with _pumping(pump, mi) as errors:
            mi.enqueue("conn-a", "A", origin_turn="")
            _until(lambda: len(reg.turns) == 1, "settled")
        assert errors == []
        (result,) = [c[1] for c in surface.calls if c[0] == "run_ended"]
        assert result.error == "internal error: RuntimeError: boom"
        assert reg.turns[0].startswith("t-")

    def test_an_unswallowed_crash_closes_the_room_and_is_raised_after_the_turns(self):
        b_in = threading.Event()
        starts: list = []

        def run_main(start):
            starts.append(start)
            if start.query == "B":
                b_in.set()
                _until(start.stop_event.is_set, "the session end")
                return ToolResult(False, session_ended=True)
            assert b_in.wait(_BOUND)
            raise RuntimeError("boom")

        surface, reg = FakeSurface(), _Registry()
        mi = MainInput()
        pump = _actor(mi, run_main, surface=surface, registry=reg)
        with _pumping(pump, mi) as errors:
            mi.enqueue("conn-b", "B", origin_turn="")
            assert b_in.wait(_BOUND)
            mi.enqueue("conn-a", "A", origin_turn="")
            _until(lambda: bool(errors), "the pump raises")
        assert [str(e) for e in errors] == ["boom"]
        # 세션 종료로 끝난 B 도, 전파한 A 도 끝 정리를 하지 않는다
        assert reg.turns == []
        assert not any(c[0] == "run_ended" for c in surface.calls)
        # 그래도 두 턴 모두 표면의 턴 묶음을 닫는다(`turn_ended` — 웹이면 턴 카드와 📋 띠의 그 턴 몫)
        assert {c[1] for c in surface.calls if c[0] == "turn_ended"} == {
            s.origin_turn for s in starts
        }

    def test_running_turns_keep_the_pump_alive_and_busy(self):
        inside, release = threading.Event(), threading.Event()

        def run_main(start):
            inside.set()
            assert release.wait(_BOUND)
            return ToolResult(True)

        asked: list = []
        policy = SimpleNamespace(
            poll_secs=None, should_stop=lambda: asked.append(1) or True
        )
        surface, mi = FakeSurface(), MainInput()
        pump = TurnsActor(
            PumpDeps(
                main_input=mi,
                agent_registry=_Registry(),
                main=SimpleNamespace(start=MainLoop.start, run=run_main),
                surface=surface,
                policy=policy,
            ),
            max_concurrent=1,
        )
        with _pumping(pump, mi) as errors:
            mi.enqueue("conn-a", "A", origin_turn="")
            assert inside.wait(_BOUND)
            idles = surface.calls.count(("idle",))
            assert pump.should_stop() is False and asked == []  # 도는 턴이 일이다
            pump.idle()
            assert (
                surface.calls.count(("idle",)) == idles
            )  # 바쁜 방은 한가함을 알리지 않는다
            release.set()
            # 창구가 턴을 닫은 뒤에 액터가 정지 칸을 비우고 한가함을 알린다 — 한가함을 기다린다
            _until(
                lambda: surface.calls.count(("idle",)) > idles, "the room goes quiet"
            )
            assert pump.should_stop() is True and asked == [1]
        assert errors == []

    def test_terminal_reading_takes_half_the_wait(self):
        """터미널을 읽는 표면이면 시한의 반은 터미널이다(직렬과 같다) — 읽었으면 상자는 남은 반만 기다린다."""
        reads: list = []
        mi = MainInput()
        pump = TurnsActor(
            PumpDeps(
                main_input=mi,
                agent_registry=_Registry(),
                main=SimpleNamespace(start=MainLoop.start, run=lambda s: None),
                surface=FakeSurface(),
                policy=ForeverPolicy(),
                read_terminal=lambda t: reads.append(t) or False,
            ),
            max_concurrent=1,
        )
        assert pump.take(0.02) is None and reads == [0.01]


# ── 실제 조립 ───────────────────────────────────────────────────

CAPS = ModelCapabilities(
    context_window=65536, max_output_tokens=4096, supports_thinking=False
)


def _call(action: str, **kw) -> str:
    return json.dumps({"action": action, **kw})


def _complete_all(result: str):
    """꼬리가 말하는 닫을 id 전부로 `complete`."""

    def step(messages, kw):
        m = re.search(
            r"listing in `answers` the ids it covers \(([^)]*)\)",
            str(messages[-1].get("content") or ""),
        )
        ids = re.findall(r'"([a-z]-\d+)"', m.group(1)) if m else []
        return _call("complete", result=result, answers=ids)

    return step


class _Renderer(MinimalRenderer):
    """답이 올 수 있는 표면 — 웹처럼 사람에게 물을 수 있다."""

    def can_prompt(self) -> bool:
        return True


class _Provider:
    """턴의 스레드(``main-<턴>``)로 그 턴의 소유자를 찾아 그의 대본을 한 줄씩 — 다 떨어지면 `complete`."""

    def __init__(self, post: PostOffice, scripts: dict[str, list]):
        self.post = post
        self.scripts = {k: list(v) for k, v in scripts.items()}
        self.turn_of: dict[str, str] = {}
        self._lock = threading.Lock()

    def call(self, messages, system, model, capabilities, **kw):
        tid = threading.current_thread().name.removeprefix("main-")
        owner = {t.id: t.owner for t in self.post.turns()}.get(tid, "")
        with self._lock:
            self.turn_of.setdefault(owner, tid)
            script = self.scripts.get(owner) or []
            step = script.pop(0) if script else _complete_all(f"{owner} done")
        if callable(step):
            step = step(messages, kw)
        return step if isinstance(step, LLMResponse) else LLMResponse(content=step)


class _Surface:
    """펌프 표면 — 런 끝을 그 턴(스레드)과 함께 적는다. 명령은 ``/compact``(웹의 것과 같이 컨텍스트를 접는다)와
    ``/mark``(받은 정지·턴·컨텍스트의 턴을 적기만 한다)."""

    graceful_interrupt = True

    def __init__(self):
        self.ctx = None
        self.lock = threading.Lock()
        self.stop: threading.Event | None = None
        self.names: dict[str, str] = {}  # 접속 → 별명 (`_Room.say`)
        self.ended: list[tuple[str, object]] = []
        self.compacts: list[tuple] = []
        self.marks: list[tuple] = []
        self.failures: list = []

    def idle(self):
        pass

    def busy(self):
        pass

    def echo(self, item):
        pass

    def turn_began(self, turn, opened, stop):
        pass

    def person_name(self, owner):
        return self.names.get(owner, "")

    def turn_ended(self, turn):
        pass

    def bind_stop(self, event):
        self.stop = event

    def bound_stop(self):
        return self.stop

    def is_command(self, text):
        return text in ("/compact", "/mark")

    def route(self, text, *, item=None, stop, origin_turn):
        if text == "/mark":
            with self.lock:
                self.marks.append((origin_turn, stop, self.ctx._origin()))
            return True
        if text != "/compact":
            return False
        result = self.ctx.compact_now()
        with self.lock:
            self.compacts.append(
                (origin_turn, result.disabled, self.ctx._origin(), stop)
            )
        return True

    def run_starting(self, start):
        pass

    def run_ended(self, result):
        with self.lock:
            self.ended.append((threading.current_thread().name, result))

    def run_failed(self, exc):
        with self.lock:
            self.failures.append(exc)
        return True

    def turns_ended(self) -> dict[str, object]:
        with self.lock:
            return {name.removeprefix("main-"): r for name, r in self.ended}


class _Room:
    """실제 조립 하나 — 웹 수명(SHUTDOWN 까지), 병렬 턴 ``parallel`` 개."""

    def __init__(
        self,
        root: Path,
        scripts: dict[str, list],
        *,
        parallel: int = 2,
        turn_scoping: bool = True,
        resume: bool = False,
    ):
        self.surface = _Surface()
        self.main_input = MainInput(is_command=self.surface.is_command)
        self.provider = _Provider(self.main_input.post, scripts)
        self.renderer = _Renderer(Console(file=io.StringIO(), width=200))
        set_renderer(self.renderer)
        binding = make_binding(provider=self.provider, capabilities=CAPS, model="m")
        self.ctx = ContextManager(root / "s", binding=binding, resume=resume)
        self.surface.ctx = self.ctx
        self.spec = SessionSpec(
            binding=binding,
            session=SimpleNamespace(session_id="pt13"),
            ctx=self.ctx,
            mcp_manager=None,
            knob_args=None,
            hooks_config=None,
            max_turns=12,
            max_depth=2,
            verbose=False,
            record_turns=False,
            parallel_turns=parallel,
            turn_scoping=turn_scoping,
        )
        self.stores = build_session_stores(self.spec, main_input=self.main_input)
        self.owners = build_session_owners(
            self.spec, self.stores, renderer=self.renderer
        )
        self.reg = self.owners.agent_registry
        self.wired = wire_session(
            self.spec,
            self.stores,
            self.owners,
            surface=self.surface,
            policy=ForeverPolicy(),
        )
        self.errors: list = []
        self._thread = threading.Thread(target=self._pump, daemon=True, name="pump")

    def _pump(self):
        try:
            self.wired.pump.run()
        except BaseException as exc:
            self.errors.append(exc)

    def say(self, conn: str, text: str, nickname: str) -> dict:
        self.surface.names[conn] = nickname
        return self.main_input.enqueue(conn, text, nickname=nickname, origin_turn="")

    def history(self) -> list[dict]:
        path = self.ctx.history_path
        return [json.loads(line) for line in path.read_text("utf-8").splitlines()]

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        try:
            self.main_input.close()
            self._thread.join(_BOUND)
            assert not self._thread.is_alive()
        finally:
            teardown_session(
                None,
                self.ctx,
                agent_registry=self.reg,
                monitors=self.stores.monitors,
                schedules=self.stores.schedules,
                harness=self.owners.auditor,
                jobs=self.stores.jobs,
            )


@pytest.fixture
def room(tmp_path, monkeypatch):
    """조립을 짓는 법 — 렌더러를 되돌린다."""
    monkeypatch.chdir(tmp_path)
    before = get_renderer()
    try:
        yield lambda scripts, **kw: _Room(tmp_path, scripts, **kw)
    finally:
        set_renderer(before)


def _mail_request(rid: str, text: str, origin_turn: str):
    """에이전트 ``x`` 가 main 에게 보낸 요청(회신을 기대한다) — 레지스트리가 main 메일함에 넣는 모양 그대로,
    ``origin_turn`` 턴 앞으로(그 턴이 경계에서 흡수한다)."""
    mail = {
        "kind": "peer_message",
        "key": "x",
        "profile": "",
        "name": "",
        "success": True,
        "output": text,
        "expects_reply": True,
        "item_id": rid,
    }
    return replace(envelope_of_main_mail(mail), origin_turn=origin_turn)


def _spy(obj, name: str, calls: list) -> None:
    """``obj.name`` 을 부를 때마다 (부른 스레드, 위치 인자, 키워드 인자)를 적고 그대로 부른다."""
    real = getattr(obj, name)

    def spy(*args, **kw):
        calls.append((threading.current_thread().name, args, kw))
        return real(*args, **kw)

    setattr(obj, name, spy)


def _record_of(history: list[dict], text: str) -> dict:
    (rec,) = [r for r in history if text in str(r.get("content") or "")]
    return rec


class TestAssembled:
    def test_the_spec_picks_the_actor(self, room):
        with room({}, parallel=0) as r:
            assert type(r.wired.pump) is MainActor
        with room({}, parallel=3) as r:
            assert type(r.wired.pump) is TurnsActor
            assert r.wired.pump._turns.max_concurrent == 3

    def test_two_people_run_at_once(self, room):
        """B 의 첫 모델 호출은 A 의 호출이 막힌 동안 시작해 끝난다(HOL 독립). 런마다 자기 사람의 요청만 들고, 기록은
        그 턴의 것이다."""
        seen: dict = {}
        box: dict = {}

        def a_blocks_until_b_ends(messages, kw):
            r = box["r"]

            def b_closed() -> bool:
                tb = r.provider.turn_of.get("conn-b")
                open_ids = [t.id for t in r.main_input.post.turns()]
                return tb in r.surface.turns_ended() and tb not in open_ids

            # B 의 턴은 B 의 표면 런 끝 뒤(B 의 스레드)에 닫힌다 — 닫힘을 기다린다
            _until(b_closed, "B's turn closes")
            seen["open"] = [t.id for t in r.main_input.post.turns()]
            r.main_input.post.check_consistency()
            return _complete_all("A done")(messages, kw)

        scripts = {
            "conn-a": [a_blocks_until_b_ends],
            "conn-b": [_complete_all("B done")],
        }
        with room(scripts) as r:
            box["r"] = r
            box["a"] = r.say("conn-a", "TASK-A hello", "ann")
            _until(lambda: "conn-a" in r.provider.turn_of, "A calls the model")
            box["b"] = r.say("conn-b", "TASK-B hello", "bob")
            _until(lambda: len(r.surface.ended) == 2, "both runs end")
            _until(lambda: r.main_input.post.turns() == (), "turns close")
            history = r.history()
        assert r.errors == [] and r.surface.failures == []
        ta, tb = r.provider.turn_of["conn-a"], r.provider.turn_of["conn-b"]
        assert ta != tb
        ended = r.surface.turns_ended()
        assert ended[ta].success and ended[tb].success
        assert ended[ta].human_requests == (box["a"]["id"],)
        assert ended[tb].human_requests == (box["b"]["id"],)
        # B 의 턴은 B 의 런과 함께 닫혔고 A 의 턴은 계속 돌았다
        assert seen["open"] == [ta]
        assert _record_of(history, "TASK-A hello")["origin_turn"] == ta
        assert _record_of(history, "TASK-B hello")["origin_turn"] == tb
        r.main_input.post.check_consistency()

    def test_a_persons_answer_reaches_the_turn_that_asked(self, room):
        """A 가 사람에게 묻고 기다리는 동안 B 의 턴도 열려 있다 — 답은 질문 줄의 턴(A)이 흡수한다."""
        box: dict = {}

        def b_waits_for_a(messages, kw):
            r = box["r"]
            _until(
                lambda: r.provider.turn_of.get("conn-a") in r.surface.turns_ended(), "A"
            )
            return _complete_all("B done")(messages, kw)

        scripts = {
            "conn-a": [
                _call("ask", question="TASK-A v1 or v2?"),
                _call("wait"),
                _complete_all("A done"),
            ],
            "conn-b": [b_waits_for_a],
        }
        with room(scripts) as r:
            box["r"] = r
            r.say("conn-a", "TASK-A pick one", "ann")
            _until(lambda: "conn-a" in r.provider.turn_of, "A calls the model")
            r.say("conn-b", "TASK-B hello", "bob")
            _until(lambda: "conn-b" in r.provider.turn_of, "B calls the model")
            _until(lambda: r.reg.open_human_questions(), "A asks")
            (q,) = r.reg.open_human_questions()
            asked_in = r.main_input.post.row(q.id).origin_turn
            assert r.reg.answer_question(q.id, "use v2 please", by="user:ann") == ""
            _until(lambda: len(r.surface.ended) == 2, "both runs end")
            history = r.history()
        assert r.errors == [] and r.surface.failures == []
        ta = r.provider.turn_of["conn-a"]
        assert asked_in == ta and r.provider.turn_of["conn-b"] != ta
        assert _record_of(history, "use v2 please")["origin_turn"] == ta
        assert r.surface.turns_ended()[ta].success

    def test_compact_runs_in_its_turn_with_the_last_finished_loops_summariser(
        self, room
    ):
        with room({}) as r:
            r.say("conn-c", "/compact", "cid")
            _until(lambda: len(r.surface.compacts) == 1, "the first /compact")
            r.say("conn-a", "TASK-A hello", "ann")
            _until(lambda: len(r.surface.ended) == 1, "A's run ends")
            _until(lambda: r.main_input.post.turns() == (), "A's turn closes")
            r.say("conn-c", "/compact", "cid")
            _until(lambda: len(r.surface.compacts) == 2, "the second /compact")
        assert r.errors == []
        (t1, off1, ctx1, stop1), (t2, off2, ctx2, stop2) = r.surface.compacts
        assert off1 is True  # 끝난 루프가 아직 없다 — 직렬의 첫 런 앞과 같다
        assert off2 is False  # 끝난 A 의 루프의 요약기
        assert t1.startswith("t-") and (ctx1, ctx2) == (
            t1,
            t2,
        )  # 그 턴 구간 안에서 돌았다
        assert isinstance(stop1, LinkedStop) and isinstance(stop2, LinkedStop)
        assert len(r.surface.ended) == 1  # 명령은 런을 열지 않는다

    def test_what_a_turn_absorbs_mid_run_is_that_turns(self, room):
        """런 도중 경계가 흡수한 것은 그 턴의 것이다 — 같은 사람이 친 명령은 그 턴의 턴·정지로 라우팅되고, 그 턴 앞으로
        온 에이전트의 요청은 그 턴의 빚으로 적히고, main 의 `reply` 는 그 턴이 든 빚을 갚는다."""
        box: dict = {}

        def absorb_then(messages, kw):
            r, tid = box["r"], threading.current_thread().name.removeprefix("main-")
            box["tid"], box["stop"] = tid, r.wired.pump._stops[tid]
            r.main_input.post.deliver(_mail_request("r-901", "TASK-A2 a number?", tid))
            r.say("conn-a", "/mark", "ann")
            return _call("shell", command="true")

        def reply_to_it(messages, kw):
            box["held"] = box["r"].main_input.post.row("r-901").held_by
            return _call("reply", id="r-901", text="TASK-A2 42")

        def after_the_reply(messages, kw):
            box["paid"] = box["r"].main_input.post.row("r-901")
            return _complete_all("A done")(messages, kw)

        scripts = {"conn-a": [absorb_then, reply_to_it, after_the_reply]}
        owes: list = []
        sent: list = []
        with room(scripts) as r:
            box["r"] = r
            _spy(r.reg, "note_owes", owes)
            _spy(r.reg, "_deliver_peer_reply", sent)
            r.say("conn-a", "TASK-A hello", "ann")
            _until(lambda: len(r.surface.ended) == 1, "A's run ends")
        assert r.errors == [] and r.surface.failures == []
        tid = box["tid"]
        # 명령: 그 턴의 턴 id·정지로, 그 턴 구간 안에서
        assert r.surface.marks == [(tid, box["stop"], tid)]
        # 메일: 엔진이 적는 빚은 그 턴의 것
        assert [kw["origin_turn"] for _, a, kw in owes if kw.get("id") == "r-901"] == [
            tid
        ]
        assert box["held"] == tid
        # 갚음: 그 턴이 든 빚을 그 턴의 `reply` 가 — 요청자는 없지만 갚은 채 닫혔다
        ((thread, (to, frm, _text), kw),) = sent
        assert (thread, to, frm, kw["re"], kw.get("stopped", False)) == (
            f"main-{tid}",
            "x",
            "main",
            "r-901",
            False,
        )
        assert box["paid"].state == "closed"

    def test_a_stopped_turn_answers_the_debts_it_holds(self, room):
        """■ 로 멈춘 턴은 그 턴이 든 빚에 정지 회신을 보낸다 — 그 턴의 스레드에서, 그 턴의 빚으로."""
        box: dict = {}
        started = threading.Event()

        def absorb_then(messages, kw):
            tid = threading.current_thread().name.removeprefix("main-")
            box["tid"] = tid
            box["r"].main_input.post.deliver(
                _mail_request("r-902", "TASK-A2 a number?", tid)
            )
            return _call("shell", command="true")

        def held_until_stopped(messages, kw):
            started.set()
            _until(kw["interrupt_check"], "the stop")
            return LLMResponse(content="", stop_reason="interrupted")

        sent: list = []
        with room({"conn-a": [absorb_then, held_until_stopped]}) as r:
            box["r"] = r
            _spy(r.reg, "_deliver_peer_reply", sent)
            r.say("conn-a", "TASK-A hello", "ann")
            assert started.wait(_BOUND)
            r.surface.bound_stop().set()  # ■
            _until(lambda: len(r.surface.ended) == 1, "A's run stops")
        assert r.errors == [] and r.surface.failures == []
        ((thread, (to, frm, _text), kw),) = sent
        assert (thread, to, frm, kw["re"], kw["stopped"]) == (
            f"main-{box['tid']}",
            "x",
            "main",
            "r-902",
            True,
        )

    def test_the_rooms_stop_stops_both_turns(self, room):
        started = {k: threading.Event() for k in ("conn-a", "conn-b")}

        def held_until_stopped(owner):
            def step(messages, kw):
                started[owner].set()
                _until(kw["interrupt_check"], "the stop")
                return LLMResponse(content="", stop_reason="interrupted")

            return step

        scripts = {
            "conn-a": [held_until_stopped("conn-a")],
            "conn-b": [held_until_stopped("conn-b")],
            "conn-c": [_complete_all("C done")],
        }
        with room(scripts) as r:
            r.say("conn-a", "TASK-A hello", "ann")
            r.say("conn-b", "TASK-B hello", "bob")
            assert started["conn-a"].wait(_BOUND) and started["conn-b"].wait(_BOUND)
            r.surface.bound_stop().set()  # ■
            _until(lambda: len(r.surface.ended) == 2, "both runs stop")
            _until(lambda: r.main_input.post.turns() == (), "both turns close")
            r.say("conn-c", "TASK-C hello", "cid")
            _until(lambda: len(r.surface.ended) == 3, "C runs")
        assert r.errors == []
        ended = r.surface.turns_ended()
        stopped = [ended[r.provider.turn_of[k]] for k in ("conn-a", "conn-b")]
        assert all(not res.success for res in stopped)
        assert ended[r.provider.turn_of["conn-c"]].success


# ── +pt.14: 턴을 맡는 쪽과 닫는 순서 ───────────────────────────────


def _interrupted_start(made: list, before=None):
    """`start()` 를 기다리는 동안 Ctrl+C 를 맞은 턴 스레드 — 스레드는 띄우고 펌프에 `KeyboardInterrupt` 를 던진다.
    ``before`` 는 던지기 전에 부른다."""

    class _Interrupted(threading.Thread):
        def start(self):
            super().start()
            made.append(self)
            if before is not None:
                before()
            raise KeyboardInterrupt

    return SimpleNamespace(
        Thread=_Interrupted,
        Lock=threading.Lock,
        RLock=threading.RLock,
        Event=threading.Event,
    )


class TestTurnClaim:
    """+pt.14: 턴은 그 스레드와 펌프 가운데 먼저 쥔 쪽 하나가 맡는다 — 남는 턴 스레드도, 두 번 닫히는 턴도 없다."""

    def test_a_thread_that_claimed_its_turn_closes_it_and_the_pump_waits(
        self, monkeypatch
    ):
        """스레드가 이미 턴을 쥐고 런에 들었다 — 펌프는 그 턴을 닫지 않고 그 스레드를 기다린 뒤 다시 던진다. 턴은 그
        스레드가 한 번 닫는다(방이 닫혀 런이 멈춘 뒤)."""
        in_run = threading.Event()

        def run_main(start):
            in_run.set()
            _until(start.stop_event.is_set, "the room closes")
            return ToolResult(False, error="stopped", stopped=True)

        made: list = []
        mi, reg, surface = MainInput(), _Registry(), FakeSurface()
        pump = _actor(mi, run_main, surface=surface, registry=reg)
        monkeypatch.setattr(
            pump_mod,
            "threading",
            _interrupted_start(made, before=lambda: in_run.wait(_BOUND)),
        )
        with _pumping(pump, mi) as errors:
            mi.enqueue("conn-a", "A", origin_turn="")
            _until(lambda: errors, "the pump raises")
            (thread,) = made
            # 펌프가 던졌을 때는 이미 — 그 스레드가 끝났고, 턴은 한 번 닫혔다
            assert not thread.is_alive()
            assert mi.post.turns() == () and pump._stops == {}
        assert [type(e) for e in errors] == [KeyboardInterrupt]
        assert len(reg.turns) == 1 and reg.dropped == reg.turns
        assert pump._failure is None
        # 말풍선은 턴을 맡은 스레드가 한 번 냈다 — 펌프는 다시 내지 않는다(두 번 뜨는 말풍선)
        assert [c for c in surface.calls if c[0] == "echo"] == [("echo", "A")]

    def test_a_thread_that_had_not_claimed_its_turn_does_nothing(self, monkeypatch):
        """펌프가 먼저 쥐었다 — 펌프가 턴을 닫고 다시 던진다. 늦게 도는 스레드는 턴을 쥐지 못해 런을 열지 않는다."""
        go, ran = threading.Event(), []
        made: list = []
        mi, reg, surface = MainInput(), _Registry(), FakeSurface()
        pump = _actor(
            mi, lambda start: ran.append(start), surface=surface, registry=reg
        )
        real_turn = pump._turn

        def held_turn(*args):
            assert go.wait(_BOUND)
            real_turn(*args)

        pump._turn = held_turn
        monkeypatch.setattr(pump_mod, "threading", _interrupted_start(made))
        with _pumping(pump, mi) as errors:
            mi.enqueue("conn-a", "A", origin_turn="")
            _until(lambda: errors, "the pump raises")
            assert mi.post.turns() == () and pump._stops == {}
            (thread,) = made
            assert thread.is_alive() and thread not in pump._threads
            go.set()
            thread.join(_BOUND)
            assert not thread.is_alive()
        assert [type(e) for e in errors] == [KeyboardInterrupt]
        assert ran == [] and reg.turns == [] and len(reg.dropped) == 1
        assert ("idle",) in surface.calls and pump._failure is None
        # 말풍선은 펌프가 한 번 냈다 — 늦게 돈 스레드는 내지 않는다
        assert [c for c in surface.calls if c[0] == "echo"] == [("echo", "A")]

    def test_a_turn_whose_thread_cannot_start_still_shows_its_words(self, monkeypatch):
        """턴 스레드를 띄우지 못했다 — 펌프가 턴을 쥐고 그 스레드가 낼 말풍선을 낸 뒤(받은 말이 화면에서 사라지지 않게)
        턴을 닫고 다시 던진다. 턴 묶음은 열리지 않았다."""

        class _NoThread(threading.Thread):
            def start(self):
                raise RuntimeError("can't start new thread")

        mi, reg, surface = MainInput(), _Registry(), FakeSurface()
        pump = _actor(mi, lambda start: None, surface=surface, registry=reg)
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
        assert [str(e) for e in errors] == ["can't start new thread"]
        assert [c for c in surface.calls if c[0] == "echo"] == [("echo", "A")]
        assert not any(c[0] == "turn_began" for c in surface.calls)

    def test_the_office_closes_the_turn_before_the_room_goes_idle(self):
        """턴을 닫는 순서 — 창구의 턴 → 그 턴의 체크인 기억(`drop_mailbox`) → 액터의 정지 칸(마지막이면 한가함). 방이
        한가하다고 알릴 때 창구에 열린 턴이 없다."""
        seen: list = []
        mi, reg = MainInput(), _Registry()

        class _Sees(FakeSurface):
            def idle(self):
                super().idle()
                if threading.current_thread().name.startswith("main-"):
                    seen.append((mi.post.turns(), list(reg.dropped)))

        starts: list = []
        pump = _actor(
            mi,
            lambda start: starts.append(start) or ToolResult(True),
            surface=_Sees(),
            registry=reg,
        )
        with _pumping(pump, mi) as errors:
            mi.enqueue("conn-a", "A", origin_turn="")
            _until(lambda: seen, "the room goes quiet")
        assert errors == []
        (start,) = starts
        assert seen == [((), [start.origin_turn])]


class TestTurnOwnershipAssembled:
    """+pt.14 의 실제 조립 — 제자리 대기의 사람 입력과 계측 줄이 턴의 것이다."""

    def test_a_waiting_turn_takes_only_its_owners_words_and_another_owner_waits_for_a_turn(
        self, room
    ):
        """턴이 하나뿐인 방(상한 1)에서 앨리스의 턴이 제자리에서 기다린다. 그 사이 밥이 친 명령과 말은 앨리스의 대기가
        받지 않는다 — 턴 없이(``""``) 라우팅되지도, 앨리스를 깨우지도 않는다. 밥의 것은 앨리스의 턴이 닫힌 뒤 밥의 턴이
        받는다(명령은 그 턴 안에서). 앨리스는 자기 말에 깬다."""
        box: dict = {}

        def after_the_wait(messages, kw):
            post = box["r"].main_input.post
            box["woke_with"] = json.dumps(messages, ensure_ascii=False)
            # 병렬에서 턴 없이 든 줄은 생기지 않는다
            box["unheld"] = [
                r.rid
                for r in post.rows()
                if r.dst == "main" and r.state == "picked" and not r.held_by
            ]
            return _complete_all("A done")(messages, kw)

        scripts = {
            "conn-a": [
                _call("ask", question="TASK-A v1 or v2?"),
                _call("wait"),
                after_the_wait,
            ]
        }
        with room(scripts, parallel=1) as r:
            box["r"] = r
            r.say("conn-a", "TASK-A hello", "ann")
            _until(lambda: "conn-a" in r.provider.turn_of, "A calls the model")
            ta = r.provider.turn_of["conn-a"]
            _until(lambda: ta in r.main_input.post.waiting_addresses(), "A waits")
            r.say("conn-b", "/mark", "bob")
            r.say("conn-b", "TASK-B hello", "bob")
            r.say("conn-a", "TASK-A more", "ann")
            _until(lambda: len(r.surface.ended) == 2, "both runs end")
            _until(lambda: r.main_input.post.turns() == (), "turns close")
            history = r.history()
        assert r.errors == [] and r.surface.failures == []
        assert "TASK-A more" in box["woke_with"]
        assert "TASK-B hello" not in box["woke_with"]
        assert box["unheld"] == []
        ((turn, stop, ctx_turn),) = r.surface.marks
        assert turn.startswith("t-") and turn != ta and ctx_turn == turn
        assert isinstance(stop, LinkedStop)
        tb = r.provider.turn_of["conn-b"]
        assert tb not in ("", ta)
        assert _record_of(history, "TASK-B hello")["origin_turn"] == tb
        assert _record_of(history, "TASK-A more")["origin_turn"] == ta

    def test_a_turns_lock_rows_name_the_turn_after_its_history_does(
        self, room, monkeypatch
    ):
        """병렬 턴의 런이 쥔 부수효과 락의 계측 줄(`concurrency.jsonl`)은 그 턴 id 를 ``owner`` 로 적는다 — 그 줄을 쓸 때
        history 에 이미 그 턴의 레코드가 있다. 그래서 재개(`item_ids.observe_records`)는 그 번호 뒤에서 잇는다: 턴 id 는
        재개 뒤 다시 나올 수 있지만(기록을 남기지 않은 턴), 계측 줄에 적힌 턴은 아니다."""
        from agent_cli import concurrency_metrics
        from agent_cli.tools import effect_lock

        effect_lock.set_scope("conflict")
        box: dict = {}
        in_history: list = []
        real_emit = concurrency_metrics.emit

        def emit(event, **fields):
            if event != "lock":
                return real_emit(event, **fields)
            lines = box["r"].ctx.history_path.read_text("utf-8").splitlines()
            turns = {json.loads(line).get("origin_turn") for line in lines}
            in_history.append(fields.get("owner") in turns)
            real_emit(event, **fields)

        monkeypatch.setattr(concurrency_metrics, "emit", emit)
        with room({"conn-a": [_call("shell", command="true")]}) as r:
            box["r"] = r
            folder = Path(r.ctx.session_dir)
            concurrency_metrics.enable(folder)
            r.say("conn-a", "TASK-A hello", "ann")
            _until(lambda: len(r.surface.ended) == 1, "A's run ends")
            history = r.history()
        ta = r.provider.turn_of["conn-a"]
        rows = [
            json.loads(line)
            for line in (folder / concurrency_metrics.FILE_NAME)
            .read_text("utf-8")
            .splitlines()
        ]
        locks = [row for row in rows if row["event"] == "lock"]
        assert locks and {row["owner"] for row in locks} == {ta}
        # 요청의 단계 줄도 그 턴의 것이다 — 줄 서는 때(enqueue)에는 아직 턴이 없다
        steps = [(r["phase"], r.get("turn")) for r in rows if r["event"] == "turn"]
        assert steps == [("enqueue", None), ("dispatch", ta), ("complete", ta)]
        assert in_history and all(in_history)
        assert _record_of(history, "TASK-A hello")["origin_turn"] == ta
        monkeypatch.setattr(item_ids, "_last", 0)
        item_ids.observe_records(folder)
        assert item_ids.number_of(item_ids.next_id(item_ids.TURN)) > item_ids.number_of(
            ta
        )
