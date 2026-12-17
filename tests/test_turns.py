"""F7 `+pt.12` — 턴 장부와 턴별 우편 (docs/parallel-turns/PORT_DESIGN.md F7, D1·D2·D2-b).

라이브러리만이다 — 펌프·웹은 아직 턴을 열지 않는다. 여기서 고정하는 것:

- 장부: 턴 id 는 공유 카운터의 ``t-N``(D1)이고 재개하면 기록에서 잇는다. 동시에 열린 턴은 상한까지(시스템 턴도 센다).
  한 사람의 열린 턴은 하나 — 그의 다음 말은 새 턴을 열지 않고 그 턴이 흡수한다(D2).
- 라우팅(D2-b): 끝난 턴 앞으로 온 회신은 그 소유자의 다음 턴, 무소유 우편(모니터·예약 발화·줄이 사라진 회신)은 시스템 턴.
- 길: 루프의 흡수(`kind.intake`)·도착 조회·제자리 대기·질문·확인이 런의 턴으로 묻는다.

동시성은 Barrier·Event 로만 겹치게 하고 모든 기다림에 시한이 있다.
"""

from __future__ import annotations

import json
import threading
import types
from dataclasses import replace
from unittest.mock import MagicMock

import pytest

from agent_cli import confirm, item_ids, session_slots
from agent_cli.dialects import get as get_dialect
from agent_cli.main_input import MainInput
from agent_cli.post import envelope
from agent_cli.post.office import CLOSED, SYSTEM, PostOffice, Turn, TurnError
from agent_cli.providers.base import LLMResponse
from agent_cli.providers.capabilities import ModelCapabilities
from agent_cli.runtime import MainLoop
from agent_cli.turns import TurnRegistry
from agent_cli.wake import Mailbox, WaitingOn
from tests.loop_ports import make_ports
from tests.loopkit import make_loop
from tests.test_agents_live import make_registry, renderer  # noqa: F401

#: 모든 기다림의 시한(초) — 넘으면 테스트가 실패한다(매달리지 않는다)
_BOUND = 10

AGENT = "agent:a"
ALICE, BOB = "user:alice", "user:bob"


def _say(po: PostOffice, eid: str, owner: str) -> None:
    """``owner`` 의 말 하나 — main 앞(`MainInput.enqueue` 가 짓는 봉투와 같은 머리)."""
    po.deliver(
        envelope.words(
            eid, owner, "main", f"words {eid}", turn_owner=owner, origin_turn=""
        )
    )


def _request(po: PostOffice, rid: str, turn: str) -> None:
    """턴 ``turn`` 이 에이전트에게 보낸 요청 — 그 회신이 이 턴 앞으로 온다."""
    po.deliver(
        replace(envelope.request(rid, "main", AGENT, f"job {rid}"), origin_turn=turn)
    )


def _start(po: PostOffice, rid: str) -> None:
    """에이전트가 ``rid`` 로 런을 연다 — 요청은 줄에서 나가고 장부의 줄만 남는다."""
    assert po.next_run(AGENT, timeout=0).id == rid


def _pay(po: PostOffice, rid: str) -> None:
    """에이전트가 ``rid`` 를 갚는다 — 회신이 main 앞에 선다."""
    reply = envelope.reply(f"n-{rid}", AGENT, "main", f"answer {rid}", re=rid)
    po.pay(AGENT, rid, reply, run_id=rid)


def _monitor(po: PostOffice, eid: str) -> None:
    po.deliver(envelope.system(eid, "harness", "main", "monitor fired"))


def _ids(envs) -> list[str]:
    return [e.id for e in envs]


@pytest.fixture
def po() -> PostOffice:
    return PostOffice()


@pytest.fixture
def turns(po) -> TurnRegistry:
    return TurnRegistry(po, "main", max_concurrent=4)


def _open(turns: TurnRegistry):
    got = turns.open_next(timeout=0)
    assert got is not None and got is not CLOSED
    return got


# ── 장부 ────────────────────────────────────────────────────────


class TestRegistry:
    def test_ids_come_from_the_shared_counter(self, po, turns):
        """D1: 턴 id 는 요청·배달과 같은 번호 공간의 ``t-N`` 이다."""
        assert item_ids.next_id(item_ids.USER) == "u-1"
        _say(po, "u-2", ALICE)
        turn, env = _open(turns)
        assert (turn, env.id) == (Turn("t-2", ALICE), "u-2")
        assert item_ids.next_id(item_ids.REPLY) == "r-3"

    def test_resume_continues_the_turn_numbers_from_the_records(
        self, po, turns, tmp_path
    ):
        """재개: 턴은 저장하지 않는다 — 기록의 ``origin_turn`` 이 공유 카운터를 잇는다(`item_ids.observe_records`)."""
        (tmp_path / "history.jsonl").write_text(
            json.dumps({"role": "user", "content": "x", "origin_turn": "t-7"}) + "\n",
            encoding="utf-8",
        )
        item_ids.observe_records(tmp_path)
        _say(po, "u-a", ALICE)
        assert _open(turns)[0].id == "t-8"

    def test_a_turn_that_left_no_record_may_be_numbered_again_after_resume(
        self, po, turns, tmp_path, monkeypatch
    ):
        """기록을 남기지 않은 턴의 번호는 어디에도 없다 — 재개 뒤 다시 나올 수 있고, 그 번호를 가리키는 것도 없다
        (라우팅한 명령의 ``u-N`` 과 같은 규칙). 장부는 재개할 때 비어 있다."""
        _say(po, "u-a", ALICE)
        recorded, _ = _open(turns)
        turns.close(recorded.id)
        _say(po, "u-b", BOB)
        unrecorded, _ = _open(turns)
        (tmp_path / "history.jsonl").write_text(
            json.dumps({"role": "user", "content": "x", "origin_turn": recorded.id})
            + "\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(item_ids, "_last", 0)  # 새 프로세스
        item_ids.observe_records(tmp_path)
        fresh = PostOffice()
        assert TurnRegistry(fresh, "main", max_concurrent=1).open_turns() == ()
        _say(fresh, "u-c", ALICE)
        again, _ = _open(TurnRegistry(fresh, "main", max_concurrent=1))
        assert again.id == unrecorded.id

    def test_the_cap_must_admit_a_turn(self, po):
        with pytest.raises(ValueError, match="at least 1"):
            TurnRegistry(po, "main", max_concurrent=0)

    def test_open_close_and_list(self, po, turns):
        _say(po, "u-1", ALICE)
        _say(po, "u-2", BOB)
        a, _ = _open(turns)
        b, _ = _open(turns)
        assert turns.open_turns() == (a, b)
        turns.close(a.id)
        assert turns.open_turns() == (b,)
        with pytest.raises(TurnError, match="not an open turn"):
            turns.close(a.id)
        # 남의 턴이 닫혀도 열린 턴은 잊지 않는다 — 그 턴을 가리키는 줄·봉투가 없어도
        assert po.absorb("main", origin_turn=b.id) == ()
        turns.close(b.id)
        assert turns.open_turns() == ()

    def test_nothing_waiting_times_out_and_a_closed_box_wins(self, po, turns):
        assert turns.open_next(timeout=0) is None
        _say(po, "u-1", ALICE)
        po.close("main")
        assert turns.open_next(timeout=0) is CLOSED

    def test_quiet_mail_does_not_open_a_turn(self, po, turns):
        """깨우지 않는 봉투는 턴을 열지 않는다 — 그 소유자의 다음 턴이 경계에서 읽는다."""
        quiet = envelope.reply("n-1", AGENT, "main", "stopped", re="r-1", wakes=False)
        po.deliver(quiet)
        assert turns.open_next(timeout=0) is None
        _monitor(po, "n-2")
        turn, env = _open(turns)
        assert (turn.owner, env.id) == (SYSTEM, "n-2")
        assert _ids(po.absorb("main", origin_turn=turn.id)) == ["n-1"]

    def test_a_known_turn_id_is_refused_without_taking_anything(self, po):
        _say(po, "u-1", ALICE)
        _say(po, "u-2", BOB)
        po.next_turn("main", timeout=0, limit=4, new_id=lambda: "t-1")
        with pytest.raises(TurnError, match="already a turn"):
            po.next_turn("main", timeout=0, limit=4, new_id=lambda: "t-1")
        assert _ids(po.queued("main")) == ["u-2"]
        po.check_consistency()


class _WaitSeen(threading.Condition):
    """누가 `wait` 에 들어가면 ``entered`` 를 세운다 — 기다림에 들어간 뒤에 깨우는 것을 순서로 고정한다(잠으로가 아니라)."""

    def __init__(self):
        super().__init__()
        self.entered = threading.Event()

    def wait(self, timeout=None):
        self.entered.set()
        return super().wait(timeout)


class TestCap:
    def test_a_full_registry_opens_the_next_turn_when_one_closes(self):
        cv = _WaitSeen()
        po = PostOffice(cv)
        turns = TurnRegistry(po, "main", max_concurrent=1)
        _say(po, "u-1", ALICE)
        _say(po, "u-2", BOB)
        a, _ = _open(turns)
        assert turns.open_next(timeout=0) is None  # 상한 — B 는 기다린다
        cv.entered.clear()  # 시한 0 의 `wait_for` 도 `wait(0)` 을 한 번 부른다
        got: list = []
        waiter = threading.Thread(
            target=lambda: got.append(turns.open_next(timeout=_BOUND * 3))
        )
        try:
            waiter.start()
            assert cv.entered.wait(_BOUND)
            # 닫기는 락을 잡아야 하므로 기다리는 쪽이 락을 놓은(잠든) 뒤에 돈다 — 닫기가 깨워야 곧 연다
            turns.close(a.id)
            waiter.join(timeout=_BOUND)
            assert not waiter.is_alive()
        finally:
            po.close("main")
            waiter.join(timeout=_BOUND)
        (opened,) = got
        assert (opened[0].owner, opened[1].id) == (BOB, "u-2")

    def test_the_system_turn_counts_toward_the_cap(self, po):
        """D2-b: 무소유 우편이 여는 시스템 턴도 상한 안이다."""
        turns = TurnRegistry(po, "main", max_concurrent=1)
        _monitor(po, "n-1")
        _say(po, "u-2", ALICE)
        system, _ = _open(turns)
        assert system.owner == SYSTEM
        assert turns.open_next(timeout=0) is None
        turns.close(system.id)
        assert _open(turns)[0].owner == ALICE

    def test_two_openers_never_open_one_envelope_twice(self, po, turns):
        _say(po, "u-1", ALICE)
        _say(po, "u-2", BOB)
        start = threading.Barrier(2, timeout=_BOUND)
        got: list = []

        def opener() -> None:
            start.wait()
            got.append(turns.open_next(timeout=_BOUND))

        threads = [threading.Thread(target=opener) for _ in range(2)]
        try:
            for t in threads:
                t.start()
        finally:
            for t in threads:
                t.join(timeout=_BOUND)
        assert not any(t.is_alive() for t in threads)
        assert sorted((t.owner, e.id) for t, e in got) == [(ALICE, "u-1"), (BOB, "u-2")]
        assert len({t.id for t, _ in got}) == 2
        po.check_consistency()


# ── 라우팅 (D2·D2-b) ─────────────────────────────────────────────


class TestOwnerDrain:
    """D2: 돌고 있는 턴은 자기 소유자의 말과 자기 턴 앞으로 온 우편만 흡수한다. 다른 소유자의 말은 새 턴이 된다."""

    def test_the_owners_next_words_go_to_the_open_turn(self, po, turns):
        _say(po, "u-1", ALICE)
        a, _ = _open(turns)
        _say(po, "u-2", ALICE)
        _say(po, "u-3", BOB)
        _say(po, "u-4", ALICE)
        # A 의 말이 먼저 섰어도 새 턴은 B 의 말이 연다 — A 의 말은 A 의 열린 턴에 간다
        b, env = _open(turns)
        assert (b.owner, env.id) == (BOB, "u-3")
        assert turns.open_next(timeout=0) is None
        assert _ids(po.absorb("main", origin_turn=a.id)) == ["u-2", "u-4"]
        assert _ids(po.absorb("main", origin_turn=b.id)) == []

    def test_a_reply_goes_to_the_turn_that_asked(self, po, turns):
        _say(po, "u-1", ALICE)
        _say(po, "u-2", BOB)
        a, _ = _open(turns)
        b, _ = _open(turns)
        _request(po, "r-3", b.id)
        _start(po, "r-3")
        _pay(po, "r-3")
        assert _ids(po.absorb("main", origin_turn=a.id)) == []
        assert _ids(po.absorb("main", origin_turn=b.id)) == ["n-r-3"]

    def test_arrivals_are_per_turn(self, po, turns):
        _say(po, "u-1", ALICE)
        _say(po, "u-2", BOB)
        a, _ = _open(turns)
        b, _ = _open(turns)
        _say(po, "u-3", BOB)
        _monitor(po, "n-4")
        seen = {
            t.id: _ids(
                po.arrivals("main", waking_only=True, words=True, origin_turn=t.id)
            )
            for t in (a, b)
        }
        assert seen == {a.id: [], b.id: ["u-3"]}
        assert po.arrived("main", waking_only=True, words=True, origin_turn=b.id) == 1
        assert po.arrived("main", waking_only=True, words=True) == 2  # 턴 없이 — 전부

    def test_a_turn_that_is_not_open_is_refused(self, po, turns):
        with pytest.raises(TurnError):
            po.absorb("main", origin_turn="t-9")
        with pytest.raises(TurnError):
            po.arrivals("main", waking_only=True, words=True, origin_turn="t-9")
        _say(po, "u-1", ALICE)
        a, _ = _open(turns)
        turns.close(a.id)
        with pytest.raises(TurnError):
            po.absorb("main", origin_turn=a.id)
        # 닫힌 턴은 장부의 줄이 가리켜 장부에 남아 있어도 흡수·조회·닫기를 받지 않는다
        _say(po, "u-2", ALICE)
        a2, _ = _open(turns)
        _request(po, "r-3", a2.id)
        turns.close(a2.id)
        with pytest.raises(TurnError):
            po.absorb("main", origin_turn=a2.id)
        with pytest.raises(TurnError):
            po.arrivals("main", waking_only=True, words=True, origin_turn=a2.id)
        with pytest.raises(TurnError):
            turns.close(a2.id)
        _start(po, "r-3")
        _pay(po, "r-3")
        assert _open(turns)[0].owner == ALICE  # 그 줄의 회신은 여전히 A 의 다음 턴으로


class TestUnownedMail:
    """D2-b: 무소유 우편은 남의 턴에 끼우지 않고 시스템 턴을 연다. 끝난 턴의 회신은 그 소유자의 다음 턴으로."""

    def test_unowned_mail_opens_the_system_turn_and_stays_there(self, po, turns):
        _say(po, "u-1", ALICE)
        a, _ = _open(turns)
        _monitor(po, "n-2")
        assert _ids(po.absorb("main", origin_turn=a.id)) == []
        system, env = _open(turns)
        assert (system.owner, env.id) == (SYSTEM, "n-2")
        _monitor(po, "n-3")
        assert _ids(po.absorb("main", origin_turn=a.id)) == []
        assert _ids(po.absorb("main", origin_turn=system.id)) == ["n-3"]

    def test_a_reply_to_a_finished_turn_opens_its_owners_next_turn(self, po, turns):
        _say(po, "u-1", ALICE)
        a, _ = _open(turns)
        _request(po, "r-2", a.id)
        _start(po, "r-2")
        turns.close(
            a.id
        )  # 회신을 기다리던 턴이 먼저 끝났다 — 그 턴을 가리키는 것은 장부의 줄뿐이다
        _pay(po, "r-2")
        nxt, env = _open(turns)
        assert (nxt.owner, env.id, env.origin_turn) == (ALICE, "n-r-2", a.id)
        assert nxt.id != a.id

    def test_a_reply_that_arrived_after_the_last_absorb_opens_the_next_turn(
        self, po, turns
    ):
        """턴이 마지막으로 흡수한 뒤, 닫히기 전에 온 회신 — 그 턴을 가리키는 것은 줄 선 봉투뿐이다."""
        _say(po, "u-1", ALICE)
        a, _ = _open(turns)
        _request(po, "r-2", a.id)
        _start(po, "r-2")
        _pay(po, "r-2")
        po.end_run(
            AGENT, run_id="r-2", outcome="done", origin_turn=""
        )  # 갚은 줄도 버려졌다
        assert po.row("r-2") is None
        turns.close(a.id)
        nxt, env = _open(turns)
        assert (nxt.owner, env.id) == (ALICE, "n-r-2")

    def test_a_reply_to_a_finished_turn_joins_the_owners_open_turn(self, po, turns):
        _say(po, "u-1", ALICE)
        a, _ = _open(turns)
        _request(po, "r-2", a.id)
        _start(po, "r-2")
        turns.close(a.id)
        _say(po, "u-3", ALICE)
        a2, _ = _open(turns)
        _pay(po, "r-2")
        assert turns.open_next(timeout=0) is None
        assert _ids(po.absorb("main", origin_turn=a2.id)) == ["n-r-2"]

    def test_a_reply_whose_request_row_is_gone_is_unowned(self, po, turns):
        """요청 줄이 사라진 회신은 턴이 없다 — 시스템 턴이 받는다(줄에서만 턴을 옮겨 적는다)."""
        _say(po, "u-1", ALICE)
        a, _ = _open(turns)
        po.deliver(envelope.reply("n-9", AGENT, "main", "late", re="r-404"))
        assert _ids(po.absorb("main", origin_turn=a.id)) == []
        system, env = _open(turns)
        assert (system.owner, env.id, env.origin_turn) == (SYSTEM, "n-9", "")

    def test_a_forgotten_turn_is_unowned(self, po, turns):
        """닫힌 뒤 아무것도 가리키지 않는 턴은 잊는다 — 그 턴이 적힌 봉투는 무소유다."""
        _say(po, "u-1", ALICE)
        a, _ = _open(turns)
        turns.close(a.id)
        po.deliver(
            replace(
                envelope.reply("n-2", AGENT, "main", "x", re="r-1"), origin_turn=a.id
            )
        )
        turn, _ = _open(turns)
        assert turn.owner == SYSTEM

    def test_serial_absorb_still_takes_everything(self, po, turns):
        _say(po, "u-1", ALICE)
        _monitor(po, "n-2")
        _say(po, "u-3", BOB)
        assert _ids(po.absorb("main")) == ["u-1", "n-2", "u-3"]


class TestWhoOwnsWords:
    """사람의 말의 소유자는 들어오는 문(`MainInput.enqueue`)이 머리에 적는다 — 창구는 주소를 읽지 않는다."""

    def test_the_connection_owns_its_words(self, po, turns):
        mi = MainInput(post=po)
        mi.enqueue("c0ffee", "one", nickname="dj", origin_turn="")
        mi.enqueue(None, "two", nickname="dj", origin_turn="")
        mi.enqueue(None, "three", origin_turn="")
        assert [e.turn_owner for e in po.queued("main")] == [
            "c0ffee",
            "user:dj",
            "user",
        ]

    def test_a_schedule_fire_is_unowned(self, po, turns):
        mi = MainInput(post=po)
        mi.enqueue(None, "nightly", nickname="dj", src="schedule:s-1", origin_turn="")
        turn, env = _open(turns)
        assert (turn.owner, env.src) == (SYSTEM, "schedule:s-1")


# ── 레지스트리·루프가 런의 턴으로 묻는다 ────────────────────────────


@pytest.fixture
def reg(tmp_path):
    r = make_registry(tmp_path)
    session_slots.set_agent_registry(r)
    try:
        yield r
    finally:
        session_slots.set_agent_registry(None)
        r.shutdown_all()


def _reg_turn(reg, owner: str, eid: str) -> Turn:
    _say(reg._post, eid, owner)
    turn, _ = reg._post.next_turn(
        "main",
        timeout=0,
        limit=4,
        new_id=lambda: item_ids.next_id(item_ids.TURN),
    )
    return turn


class TestRegistryAsksByTurn:
    def test_main_take_arrivals_and_wake_are_per_turn(self, reg):
        """main 의 흡수(`MainLoop.intake`)·메일함 포트(프로덕션 조립 그대로)는 런의 턴에 가는 것만 보고 꺼낸다."""
        main = MainLoop(
            binding=None,
            ctx=None,
            session=None,
            agent_registry=reg,
            mcp_manager=None,
            enqueue_user_message=None,
            route_message=None,
            max_turns=1,
            max_depth=1,
            verbose=False,
            record_turns=False,
            hooks_config=None,
            graceful_interrupt=False,
        )
        mb = main.ports.mailbox
        a = _reg_turn(reg, ALICE, "u-a1")
        b = _reg_turn(reg, BOB, "u-b1")
        _say(reg._post, "u-b2", BOB)
        assert mb.arrivals(a.id) == ()
        assert mb.arrivals(b.id) == ("user",)
        assert mb._mail_arrived_while_waiting(a.id) == 0
        # 남의 턴에 간 것은 이 턴의 제자리 대기를 깨우지 않는다 — 정지가 먼저 보인다
        stop = threading.Event()
        stop.set()
        assert (
            mb.wait(origin_turn=a.id, stop_event=stop, still_waiting=lambda: True)
            == "stopped"
        )
        _monitor(reg._post, "n-1")
        reg._post.deliver(
            replace(
                envelope.reply("n-2", AGENT, "main", "x", re="r-0"), origin_turn=b.id
            )
        )
        assert (
            mb.wait(origin_turn=b.id, stop_event=stop, still_waiting=lambda: True)
            == "mail"
        )
        assert main.intake(a.id) == []
        # 사람의 말(``message``)과 그 턴 앞으로 온 회신(``mail``) — 도착 순서
        assert [next(iter(i)) for i in main.intake(b.id)] == ["message", "mail"]
        assert _ids(reg._post.queued("main")) == ["n-1"]  # 무소유 — 시스템 턴의 것

    def test_boxes_of_one_run_ignore_the_turn(self, reg):
        """턴은 main 의 상자만 가른다 — 에이전트·private 상자의 조회는 턴을 보지 않는다(열린 턴이 아니어도)."""
        reg.deliver(
            "harness:x",
            mail={"kind": "job", "output": "done"},
            text="done",
            author="main",
        )
        assert (
            reg.arrived_for(
                "harness:x", waking_only=True, words=True, origin_turn="t-9"
            )
            == 1
        )

    @pytest.mark.usefixtures("renderer")
    def test_a_question_answer_goes_to_the_asking_turn(self, reg):
        a = _reg_turn(reg, ALICE, "u-a1")
        b = _reg_turn(reg, BOB, "u-b1")
        qid, err = reg.question_port().ask("Which DB?", origin_turn=a.id)
        assert err == "" and reg._post.row(qid).origin_turn == a.id
        # 다른 턴의 같은 질문은 접지 않는다 — 답은 질문 줄의 턴 하나로 간다
        other, _ = reg.question_port().ask("Which DB?", origin_turn=b.id)
        same, _ = reg.question_port().ask("Which DB?", origin_turn=a.id)
        assert other != qid and same == qid
        assert reg.answer_question(qid, "postgres", by=ALICE) == ""
        assert reg.absorb_main(b.id) == []
        (got,) = reg.absorb_main(a.id)
        assert got["mail"]["re"] == qid

    @pytest.mark.usefixtures("renderer")
    def test_a_confirm_row_carries_the_asking_turn(self, reg):
        rows: list = []

        # 줄이 열린 뒤 처음 묻는다 — 그때의 확인 줄을 적고 멈춘다
        def stopped() -> bool:
            rows.extend((r.rid, r.origin_turn) for r in reg._post.open_confirms())
            return True

        cid, decision = confirm.ask_person(
            "Dangerous command detected (`rm`)",
            "",
            confirm.safety_choices("once", "always"),
            owner="main",
            stopped=stopped,
            origin_turn="t-2",
        )
        assert decision.action == confirm.STOPPED and rows == [(cid, "t-2")]


class _TurnSpyMailbox(Mailbox):
    """엔진이 메일함 포트에 넘기는 턴을 적는다 — 흡수·도착 조회·제자리 대기와 그 둘레(+pt.14: 기다림 표시·체크인·깨울
    것·기다리는 회신). ``accept`` 가 참이면 `wait` 는 받아들여지고 곧 사람의 말로 깬다, 거짓이면 잠든 채무자
    ``agent:x`` 때문에 거절된다."""

    def __init__(self, *, accept: bool = True):
        self.asked: list[tuple[str, str]] = []
        self._accept = accept
        super().__init__(
            None, "main", take=lambda origin_turn: self._note("take", origin_turn, [])
        )

    def _note(self, what: str, origin_turn: str, out):
        self.asked.append((what, origin_turn))
        return out

    def arrivals(self, origin_turn):
        return self._note("arrivals", origin_turn, ())

    def accept_wait(self, origin_turn):
        on = WaitingOn(items=(("job:1", "job #1"),), awaited=())
        return self._note("accept_wait", origin_turn, on if self._accept else None)

    def parked_debtors(self, origin_turn):
        return self._note("parked_debtors", origin_turn, ["agent:x"])

    def debts_to(self, addrs, *, origin_turn):
        return self._note("debts_to", origin_turn, {})

    def next_checkin_s(self, ids, origin_turn):
        return self._note("next_checkin_s", origin_turn, None)

    def arm_checkin(self, ids, origin_turn):
        return self._note("arm_checkin", origin_turn, None)

    def cancel_checkin(self, origin_turn):
        self._note("cancel_checkin", origin_turn, None)

    def clear_waiting(self, origin_turn):
        self._note("clear_waiting", origin_turn, None)

    def awaited(self, origin_turn):
        return self._note("awaited", origin_turn, [])

    def wake_sources(self, origin_turn):
        return self._note("wake_sources", origin_turn, ["job #1"])

    def wait(self, *, origin_turn, stop_event, still_waiting):
        still_waiting()
        return self._note("wait", origin_turn, "input")


class TestEngineAsksByTurn:
    def _caps(self):
        return ModelCapabilities(
            context_window=32768, max_output_tokens=4096, supports_thinking=False
        )

    def test_intake_arrivals_and_wait_carry_the_run_turn(self):
        provider = MagicMock()
        provider.call.side_effect = [
            LLMResponse(content=json.dumps(r))
            for r in (
                {"action": "wait"},
                {"action": "complete", "result": "ok", "answers": ["u-1"]},
            )
        ]
        mailbox = _TurnSpyMailbox()
        loop = make_loop(
            ports=make_ports(mailbox=mailbox),
            query="Q",
            query_request_id="u-1",
            provider=provider,
            capabilities=self._caps(),
            model="m",
            dialect=get_dialect("json_fc"),
            origin_turn="t-9",
        )
        assert loop.run().success
        assert {what for what, _ in mailbox.asked} == {
            "take",
            "arrivals",
            "accept_wait",
            "next_checkin_s",
            "arm_checkin",
            "wake_sources",
            "wait",
            "awaited",
            "cancel_checkin",
            "clear_waiting",
        }
        assert {turn for _, turn in mailbox.asked} == {"t-9"}

    def test_a_refused_wait_asks_by_the_run_turn(self):
        """+pt.14: 거절된 `wait` 도 그 턴의 것으로 묻는다 — 잠든 채무자와 그에게 진 빚(`mutual_wait_refusal`)."""
        provider = MagicMock()
        provider.call.side_effect = [
            LLMResponse(content=json.dumps(r))
            for r in (
                {"action": "wait"},
                {"action": "complete", "result": "ok", "answers": ["u-1"]},
            )
        ]
        mailbox = _TurnSpyMailbox(accept=False)
        loop = make_loop(
            ports=make_ports(mailbox=mailbox),
            query="Q",
            query_request_id="u-1",
            provider=provider,
            capabilities=self._caps(),
            model="m",
            dialect=get_dialect("json_fc"),
            origin_turn="t-9",
        )
        assert loop.run().success
        asked = {what for what, _ in mailbox.asked}
        assert {"accept_wait", "parked_debtors", "debts_to"} <= asked
        assert {turn for _, turn in mailbox.asked} == {"t-9"}

    @pytest.mark.usefixtures("renderer")
    def test_a_question_carries_the_run_turn(self):
        seen = []

        class _Port:
            key = "agt-fake"

            def ask(self, text, *, origin_turn):
                seen.append(origin_turn)
                return "q-1", ""

        loop = make_loop(
            query="Q",
            provider=MagicMock(),
            capabilities=self._caps(),
            model="m",
            ports=make_ports(questions=_Port()),
            origin_turn="t-4",
        )
        op = types.SimpleNamespace(action="ask", action_input={"question": "which?"})
        turn = types.SimpleNamespace(
            thought="", record={"role": "assistant", "content": ""}
        )
        loop._dispatch._op_ask("raw", turn, op, None)
        assert seen == ["t-4"]
