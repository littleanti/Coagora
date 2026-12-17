"""F7 `+pt.14` — 턴의 소유(C8)와 턴별 깨움 (docs/parallel-turns/PORT_DESIGN.md F7).

`+pt.13` 이 턴을 열었다면 여기서는 턴이 자기 것을 갖는다. 고정하는 것:

- 런의 소유자(`constants.run_owner`): main 의 턴에 속한 런(그 턴에서 부른 스킬 런도)은 그 턴 id, 그 밖은 루프의 주소.
  `RunContext` 가 소유자와 턴을 들고, 이번 턴 꼬리의 작업 목록도 그 이름으로 고른다.
- 배달: 턴이 띄운 작업·모니터는 그 턴 소유자(사람)의 것이고(`+pt.15`), 그 보고와 턴의 체크인은 main 메일함의 그 사람
  앞으로 간다 — 그의 열린 턴이 받고, 없으면 그의 다음 턴을 연다. 창구가 잊은 턴의 체크인은 보내지 않는다.
- 깨움: 레지스트리의 사본이 main 의 줄을 그 줄의 턴으로 적고(요청·질문은 건 턴, 빚은 든 턴), `Mailbox` 가 런의 턴으로
  묻는다 — 기다리는 회신·깨울 것·잠든 채무자·빚·기다림 표시·체크인. 예약은 시스템 턴만 깨운다. 모델이 읽는 글에서 턴은
  "main" 이다.
- 질문 포트·장부: 열린 질문과 기다리는 회신이 런의 턴 것이다.
- 사람 입력: 제자리 대기는 그 턴 소유자의 말에만 깨고, 그 가운데 명령은 그 턴 안에서 라우팅한다. 다른 소유자의 말은 그의
  턴이 받는다. 런이 모두 턴인 상자에서 턴 없는 런은 아무 말도 받지 않는다.

스레드를 띄우지 않는다 — 체크인 타이머는 대역이다(`tests.test_wait_checkin.FakeTimer`).
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agent_cli import item_ids, session_slots
from agent_cli.constants import is_turn_owner, run_owner, turn_of
from agent_cli.jobs import JobRegistry
from agent_cli.loop import llm as llm_mod
from agent_cli.loop.ledger import Ledger
from agent_cli.main_input import MainInput
from agent_cli.post import envelope
from agent_cli.post.office import SYSTEM, PostOffice, TurnError
from agent_cli.providers.capabilities import ModelCapabilities
from agent_cli.runtime import commands_during_nested_wait, wait_for_human_words
from agent_cli.skills.executor import SkillLoop
from agent_cli.subagent.agent_modes import tool_agent
from agent_cli.subagent.agents_live import STATUS_WAIT_NUDGE
from agent_cli.turns import TurnRegistry
from agent_cli.wake import (
    AgentFact,
    Mailbox,
    WakeFacts,
    relation_items,
    schedule_wakes,
    shown_owner,
    wake_items,
    wake_name,
)
from tests.loop_ports import make_ports
from tests.loopkit import make_config, make_loop
from tests.mail_support import checkin_ids
from tests.test_agents_live import make_registry, renderer  # noqa: F401
from tests.test_wait_checkin import FakeTimer
from tests.test_wake_queries_table import _workerless

AGENT = "agent:a"
ALICE, BOB = "user:alice", "user:bob"
CAPS = ModelCapabilities(
    context_window=32768, max_output_tokens=4096, supports_thinking=False
)


def _say(po: PostOffice, eid: str, owner: str, text: str = "", **payload) -> None:
    """``owner`` 의 말 하나 — main 앞(`MainInput.enqueue` 가 짓는 봉투와 같은 머리)."""
    po.deliver(
        envelope.words(
            eid,
            owner,
            "main",
            text or f"words {eid}",
            turn_owner=owner,
            payload=payload,
            origin_turn="",
        )
    )


def _next_turn(po: PostOffice):
    turn, _ = po.next_turn(
        "main", timeout=0, limit=4, new_id=lambda: item_ids.next_id(item_ids.TURN)
    )
    return turn


@pytest.fixture
def reg(tmp_path):
    session_slots.set_job_registry(None)
    session_slots.set_monitor_registry(None)
    session_slots.set_schedule_registry(None)
    r = make_registry(tmp_path)
    r.checkin_timer_factory = FakeTimer
    session_slots.set_agent_registry(r)
    try:
        yield r
    finally:
        session_slots.set_agent_registry(None)
        session_slots.set_schedule_registry(None)
        r.shutdown_all()


@pytest.fixture
def jobs(tmp_path):
    j = JobRegistry(tmp_path / "jobs")
    j.deliver = lambda *a, **k: ""
    session_slots.set_job_registry(j)
    try:
        yield j
    finally:
        j.stop_all()
        session_slots.set_job_registry(None)


# ── 런의 소유자 ─────────────────────────────────────────────────


class TestRunOwner:
    @pytest.mark.parametrize(
        ("addr", "turn", "owner"),
        [
            ("main", "", "main"),
            ("main", "t-4", "t-4"),
            ("agent:k", "", "agent:k"),
            ("agent:k", "t-4", "agent:k"),
            ("skill:s-1", "t-4", "skill:s-1"),
            ("run:task_1", "t-4", "run:task_1"),
        ],
    )
    def test_only_mains_runs_belong_to_their_turn(self, addr, turn, owner):
        assert run_owner(addr, turn) == owner

    @pytest.mark.parametrize(
        ("name", "is_turn"),
        [
            ("t-4", True),
            ("t-12", True),
            ("main", False),
            ("u-4", False),
            ("agent:t-4", False),
            ("", False),
        ],
    )
    def test_a_turn_owner_is_a_turn_id(self, name, is_turn):
        assert is_turn_owner(name) is is_turn
        assert turn_of(name) == (name if is_turn else "")

    @pytest.mark.parametrize(
        ("ports", "turn", "want"),
        [
            (lambda: make_ports(owner="main"), "t-4", ("t-4", "t-4")),
            (lambda: make_ports(owner="main"), "", ("main", "")),
            (lambda: make_ports(owner="agent:k1"), "", ("agent:k1", "")),
            # 스킬 런의 포트 주인은 부른 쪽(main) — 부른 턴의 것이다
            (
                lambda: SkillLoop.make_ports(
                    agent_registry=None, owner="main", address="skill:s-1"
                ),
                "t-4",
                ("t-4", "t-4"),
            ),
        ],
    )
    def test_the_run_context_carries_the_runs_owner_and_turn(self, ports, turn, want):
        """실제 루프로 — 종류의 포트 주인과 런의 턴이 `LoopConfig.run_owner` 를 지나 도구의 `RunContext` 까지 닿는다. 도구가
        여는 확인 줄의 턴은 그 소유자에서 나온다(`constants.turn_of` — `RunContext` 는 소유자 하나만 든다)."""
        loop = make_loop(
            query="Q",
            provider=MagicMock(),
            capabilities=CAPS,
            model="m",
            ports=ports(),
            origin_turn=turn,
        )
        ctx = loop._tools._run_ctx()
        assert (loop._config.run_owner, ctx.owner, turn_of(ctx.owner)) == (
            want[0],
            *want,
        )

    def test_the_tail_lists_the_turns_own_jobs(self, jobs, monkeypatch):
        """이번 턴 꼬리의 작업 목록(`render_tail`)은 런이 띄우는 일의 주인 것 — 다른 사람의 작업은 없다. 레지스트리가 없는
        포트는 턴의 소유자를 모른다 — 주인은 런의 소유자 그대로다(`+pt.15` 의 사람 쪽은 `test_person_work`)."""
        jobs.start("sleep 60", owner="t-4")
        jobs.start("sleep 60", owner="t-5")
        captured: dict = {}

        def fake_build(**kw):
            captured.update(kw)
            return ""

        monkeypatch.setattr(
            "agent_cli.prompts.session_state.build_session_state", fake_build
        )
        caller = SimpleNamespace(
            cfg=replace(make_config(), origin_turn="t-4"),
            ctx=None,
            state=SimpleNamespace(turn=1, segment_turn0=0, ledger=Ledger()),
            _compaction_armed=set(),
        )
        llm_mod.LLMCaller._build_session_state(caller, 1000)
        assert "job #1" in captured["jobs"] and "job #2" not in captured["jobs"]


# ── 턴 앞으로의 배달 ────────────────────────────────────────────


def _job_mail(text: str = "done") -> dict:
    return {"kind": "job", "output": text, "success": True}


class TestDeliveryToATurn:
    def test_a_persons_report_goes_to_that_persons_open_turn(self, reg):
        """`+pt.15` — 사람의 일(``main:<사람>``)의 보고는 그 사람의 열린 턴이 받는다."""
        a = _next_turn_of(reg, ALICE, "u-a1")
        b = _next_turn_of(reg, BOB, "u-b1")
        assert (
            reg.deliver(f"main:{ALICE}", mail=_job_mail(), text="done", author="job")
            == ""
        )
        assert reg.absorb_main(b.id) == []
        (got,) = reg.absorb_main(a.id)
        assert got["mail"]["output"] == "done"

    def test_a_persons_report_opens_that_persons_next_turn_not_the_system_turn(
        self, reg
    ):
        """`+pt.15` — 그 사람의 턴이 닫혔으면 보고가 그의 다음 턴을 연다(시스템 턴이 아니다)."""
        a = _next_turn_of(reg, ALICE, "u-a1")
        reg._post.close_turn(a.id)
        assert (
            reg.deliver(f"main:{ALICE}", mail=_job_mail(), text="done", author="job")
            == ""
        )
        (env,) = reg._post.queued("main")
        assert (env.origin_turn, env.turn_owner) == ("", ALICE)
        assert _next_turn(reg._post).owner == ALICE

    def test_a_turn_id_is_not_an_address_for_work(self, reg):
        """`+pt.15` — 작업·모니터의 주인은 턴 id 가 아니다 — 그런 주소로 온 보고는 갈 곳이 없다(빠뜨린 곳이 드러난다)."""
        assert reg.deliver("t-999", mail=_job_mail(), text="done", author="job") == (
            'unroutable address "t-999"'
        )
        assert reg._post.queued("main") == ()

    def test_serial_main_report_carries_no_turn(self, reg):
        assert reg.deliver("main", mail=_job_mail(), text="done", author="job") == ""
        (env,) = reg._post.queued("main")
        assert env.origin_turn == ""

    def test_a_turns_checkin_goes_to_that_turn_and_closing_the_turn_forgets_it(
        self, reg, jobs
    ):
        a = _next_turn_of(reg, ALICE, "u-a1")
        b = _next_turn_of(reg, BOB, "u-b1")
        jobs.start("sleep 30", owner=f"main:{ALICE}")
        jobs.start("sleep 30", owner=f"main:{BOB}")
        ids = checkin_ids(a.id, reg)
        assert ids == frozenset({"job:1"})
        assert reg.arm_checkin(a.id, ids) == 300
        assert "still running" in reg.fire_checkin(a.id)
        (env,) = reg._post.queued("main")
        assert (env.origin_turn, env.turn_owner) == ("", ALICE)
        assert reg.absorb_main(b.id) == []
        (got,) = reg.absorb_main(a.id)
        assert got["mail"]["kind"] == "checkin" and "job #1" in got["mail"]["output"]
        assert "job #2" not in got["mail"]["output"]
        # 다시 걸면 간격이 는다 — 그 턴의 기억이다. 턴이 닫히면(펌프의 `drop_mailbox`) 걸린 것도 기억도 없다
        assert reg.arm_checkin(a.id, ids) == 600
        timer = FakeTimer.made[-1]
        assert reg.drop_mailbox(a.id) == 0
        assert timer.cancelled and reg.next_checkin_s(a.id, ids) == 300

    def test_the_mailbox_arms_measures_and_cancels_by_the_runs_turn(self, reg, jobs):
        """main 의 `Mailbox` 는 체크인을 런의 턴 이름으로 걸고, 다음 간격을 재고, 푼다 — 다른 턴의 것은 건드리지 않는다."""
        a = _next_turn_of(reg, ALICE, "u-a1")
        b = _next_turn_of(reg, BOB, "u-b1")
        jobs.start("sleep 30", owner=f"main:{ALICE}")
        ids = checkin_ids(a.id, reg)
        mb = Mailbox(reg, "main")
        mb.arm_checkin(ids, a.id)
        assert FakeTimer.made[-1].args == (a.id,)
        reg.fire_checkin(a.id)
        # 발화한 대상을 다시 기다리면 다음 단계다 — 그 턴의 기억이라 다른 턴은 첫 단계
        assert mb.next_checkin_s(ids, a.id) == 600
        assert mb.next_checkin_s(ids, b.id) == 300
        mb.arm_checkin(ids, a.id)
        timer = FakeTimer.made[-1]
        mb.cancel_checkin(b.id)
        assert not timer.cancelled
        mb.cancel_checkin(a.id)
        assert timer.cancelled


def _next_turn_of(reg, owner: str, eid: str):
    _say(reg._post, eid, owner)
    return _next_turn(reg._post)


# ── 깨울 것 ─────────────────────────────────────────────────────


@pytest.fixture
def rows(reg):
    """에이전트 ``a`` 와 세 턴의 줄 — 앨리스의 턴(a)이 건 요청을 에이전트가 들었고, 밥의 턴(b)이 건 요청은 줄 서 있고,
    에이전트가 main 에게 건 요청은 시스템 턴(s)이 들었다. 앨리스의 턴은 사람에게도 물었다."""
    _workerless(reg, "a")
    a = _next_turn_of(reg, ALICE, "u-a1")
    b = _next_turn_of(reg, BOB, "u-b1")
    assert reg.request("a", "job for a", origin_turn=a.id) == ""
    r1 = reg._post.next_run(AGENT, timeout=0).id
    assert reg.request("a", "job for b", origin_turn=b.id) == ""
    (r2,) = [e.id for e in reg._post.queued(AGENT)]
    reg.message_to_main("a", "which file?", expects_reply=True)
    s = _next_turn(reg._post)
    (r3,) = [r.rid for r in reg._post.owed_by("main", origin_turn=s.id)]
    qid, err = reg.question_port().ask("Which DB?", origin_turn=a.id)
    assert err == ""
    return SimpleNamespace(a=a.id, b=b.id, s=s.id, r1=r1, r2=r2, r3=r3, q=qid)


@pytest.mark.usefixtures("renderer")
class TestWakeByTurn:
    def test_the_registry_copy_names_mains_rows_by_their_turn(self, reg, rows):
        facts = reg.wake_facts()
        (agent,) = facts.agents
        assert agent.taken == ((rows.a, rows.r1),)
        assert set(facts.owing) == {(AGENT, rows.a), (rows.s, AGENT)}
        assert facts.queued == ((AGENT, rows.b),)
        assert facts.awaited == {
            (rows.a, rows.r1),
            (rows.b, rows.r2),
            (AGENT, rows.r3),
        }
        assert {(who, r["id"]) for who, r in facts.replies} == set(facts.awaited)
        assert facts.asked == ((rows.a, rows.q),)
        assert facts.turn_owners == ((rows.a, ALICE), (rows.b, BOB), (rows.s, SYSTEM))

    def test_the_mailbox_asks_by_the_runs_turn(self, reg, rows):
        reg.get("a").state = "busy"  # 앨리스의 턴의 요청을 들고 일한다
        mb = Mailbox(reg, "main")
        assert [r["id"] for r in mb.awaited(rows.a)] == [rows.r1]
        assert [r["id"] for r in mb.awaited(rows.b)] == [rows.r2]
        assert mb.awaited("") == []  # 턴 없는 main 의 줄은 없다
        assert mb.wake_sources(rows.a) == [
            f"{AGENT} working on your request",
            f'your question "{rows.q}" to the user',
        ]
        assert mb.wake_sources(rows.b) == [f"{AGENT} has your request queued"]
        assert mb.wake_sources(rows.s) == []
        assert mb.debts_to([AGENT], origin_turn=rows.s) == [rows.r3]
        assert mb.debts_to([AGENT], origin_turn=rows.a) == []

    def test_the_waiting_mark_and_the_parked_debtor_are_the_turns(self, reg, rows):
        """기다림 표시는 그 턴 id 로 선다 — 잠든 채무자(그 턴에게 빚진 채 기다리는 에이전트)도 그 턴의 것이다."""
        mb = Mailbox(reg, "main")
        on = mb.accept_wait(rows.a)
        assert on is not None and [r["id"] for r in on.awaited] == [rows.r1]
        assert reg._post.waiting_addresses() == {rows.a}
        mb.clear_waiting(rows.a)
        assert reg._post.waiting_addresses() == frozenset()
        reg.mark_waiting(AGENT)
        assert mb.parked_debtors(rows.a) == [AGENT]
        assert mb.parked_debtors(rows.b) == []

    def test_a_turn_with_nothing_to_wake_it_is_refused_and_unmarked(self, reg, rows):
        mb = Mailbox(reg, "main")
        assert mb.accept_wait(rows.s) is None
        assert reg._post.waiting_addresses() == frozenset()

    def test_the_checkin_finds_the_turns_queued_request(self, reg, rows):
        """체크인 줄의 "줄 선 내 요청" 자리는 그 요청을 건 턴으로 찾는다 — 봉투의 작성자(main)가 아니라 런의 소유자."""
        lines, has_agent, _ = reg.checkin_agent_lines(rows.b, {})
        assert has_agent and len(lines) == 1
        assert "has your request queued, next in line" in lines[0]

    def test_agent_status_nudges_only_the_turn_that_awaits(self, reg, rows):
        """`agent` `status` 의 "`wait` 로 마쳐라" 넛지는 부른 턴이 회신을 기다릴 때만이다."""

        def status(turn: str) -> str:
            caller = SimpleNamespace(owner="main", origin_turn=turn)
            out = tool_agent({"mode": "status"}, registry=reg, caller=caller)
            assert out.success
            return out.output

        assert STATUS_WAIT_NUDGE in status(rows.b)
        assert STATUS_WAIT_NUDGE not in status(rows.s)

    def test_the_agent_sees_mains_turn_as_main(self, reg, rows):
        """에이전트를 깨울 것에서 main 의 턴은 "main" 이다 — 모델은 턴을 모른다. 깨울 것을 가진 채 잠든 턴도."""
        mb = Mailbox(reg, AGENT)
        assert mb.wake_sources("") == ["main owes you a reply"]
        assert reg.checkin_agent_lines(AGENT, {}) == (
            ["main · owes you a reply"],
            False,
            False,
        )
        reg.mark_waiting(rows.s)  # 시스템 턴이 잠들었다 — 그를 깨울 예약이 있다
        session_slots.set_schedule_registry(
            SimpleNamespace(has_active_work=lambda: True)
        )
        assert mb.wake_sources("") == [
            "main owes you a reply (it is waiting on others)"
        ]

    def test_a_parked_turn_that_owes_the_agent_is_in_the_agents_checkin(
        self, reg, rows, jobs
    ):
        """+pt.14: main 의 턴(시스템 턴 s)이 에이전트에게 빚진 채 제자리 `wait` 에 잠들었다 — 에이전트의 체크인이 발화하면
        그 턴을 "main" 으로, 그 턴이 기다리는 것과 함께 적어 받은편지함에 배달한다. 사람 질문은 그 턴이 건 것만 그 줄에
        붙는다 — 다른 턴(a)의 질문은 아니다."""
        reg.mark_waiting(rows.s)
        jobs.start("sleep 30", owner=f"main:{SYSTEM}")  # 시스템 턴이 띄운 일
        reg.arm_checkin(AGENT, checkin_ids(AGENT, reg))
        timer = FakeTimer.made[-1]
        timer.fn(*timer.args)
        (item,) = [m for m in reg.queued_for(AGENT) if m.text.startswith("⏰ Check-in")]
        assert item.text.splitlines()[1:] == [
            "main · owes you a reply · itself waiting on job #1",
            (
                "If they are making progress, call `wait` again; if nothing reports, "
                "you are woken again in 10m."
            ),
        ]
        qid, err = reg.question_port().ask("Which branch?", origin_turn=rows.s)
        assert err == ""
        (line,), has_agent, question = reg.checkin_agent_lines(AGENT, {})
        assert line.startswith(
            "main · owes you a reply · itself waiting on job #1 "
            f'· blocked on question "{qid}" to the user, unanswered for '
        )
        assert (has_agent, question) == (False, True)

    def test_a_schedule_wakes_only_the_system_turn(self, reg, rows):
        session_slots.set_schedule_registry(
            SimpleNamespace(has_active_work=lambda: True)
        )
        mb = Mailbox(reg, "main")
        assert mb.wake_sources(rows.s) == ["a schedule"]
        assert "a schedule" not in mb.wake_sources(rows.a)
        assert "a schedule" in mb.wake_sources("")  # 직렬 main 은 그대로


class TestWakeJudgementOfTurns:
    """`wake` 의 순수 함수 — 손으로 만든 사본으로."""

    def test_schedule_wakes(self):
        facts = WakeFacts(
            (), (), (), frozenset(), frozenset(), turn_owners=(("t-3", SYSTEM),)
        )
        assert schedule_wakes("main", None) is True
        assert schedule_wakes("t-3", facts) is True
        assert schedule_wakes("t-4", facts) is False
        assert schedule_wakes("t-3", None) is False
        assert schedule_wakes("agent:k", facts) is False

    def test_names_shown_to_the_model(self):
        assert [shown_owner(n) for n in ("t-4", "main", AGENT)] == [
            "main",
            "main",
            AGENT,
        ]
        assert [wake_name(n) for n in ("t-4", "main", AGENT, "job:1")] == [
            "main",
            "main",
            "a",
            "job #1",
        ]

    def test_a_turn_that_waits_is_a_parked_debtor(self):
        """에이전트에게 빚진 턴이 기다리면 잠든 채무자다 — 그를 깨울 것이 없으면 에이전트의 근거가 아니다."""
        facts = WakeFacts(
            (AgentFact(AGENT, False, False, ()),),
            (("t-4", AGENT),),
            (),
            frozenset(),
            frozenset({"t-4"}),
        )
        assert relation_items(facts, AGENT) == []
        assert wake_items(AGENT, agents=_Agents(facts), with_schedule=False) == []
        awake = facts._replace(waiting=frozenset())
        assert relation_items(awake, AGENT) == [("t-4", "main owes you a reply")]


class _Agents:
    """`wake_items` 가 읽는 레지스트리 자리 — 사본만 낸다."""

    def __init__(self, facts: WakeFacts):
        self._facts = facts

    def wake_facts(self) -> WakeFacts:
        return self._facts


# ── 질문 포트·장부 ───────────────────────────────────────────────


@pytest.mark.usefixtures("renderer")
class TestQuestionPortByTurn:
    def test_open_questions_and_awaited_replies_are_the_turns(self, reg, rows):
        port = reg.question_port(None)
        assert port.open_questions(origin_turn=rows.a) == [(rows.q, "Which DB?")]
        assert port.open_questions(origin_turn=rows.b) == []
        assert port.open_questions(origin_turn="") == []
        assert [r["id"] for r in port.awaited(origin_turn=rows.b)] == [rows.r2]
        led = Ledger()
        led.bind_questions(port, origin_turn=rows.a)
        assert [r["id"] for r in led.awaited()] == [rows.r1]
        assert rows.q in led.questions_block(can_wait=True)
        led.bind_questions(port, origin_turn=rows.b)
        assert led.questions_block(can_wait=True) == ""

    def test_an_agents_port_is_its_own_address(self, reg, rows):
        qid, _ = reg.question_port("a").ask("Which branch?", origin_turn="")
        assert reg.question_port("a").open_questions(origin_turn="") == [
            (qid, "Which branch?")
        ]


# ── 사람 입력 ───────────────────────────────────────────────────


def _command(po: PostOffice, eid: str, owner: str, text: str) -> None:
    _say(po, eid, owner, text, command=True)


class TestWordsForATurn:
    def test_a_turn_takes_only_its_owners_words(self):
        po = PostOffice()
        turns = TurnRegistry(po, "main", max_concurrent=4)
        _say(po, "u-1", ALICE)
        _say(po, "u-2", BOB)
        a = turns.open_next(timeout=0)[0]
        b = turns.open_next(timeout=0)[0]
        _say(po, "u-3", ALICE)
        _say(po, "u-4", BOB)
        assert [e.id for e in po.words_for("main", origin_turn=a.id)] == ["u-3"]
        assert [e.id for e in po.words_for("main", origin_turn=b.id)] == ["u-4"]
        # 런이 모두 턴인 상자 — 턴 없는 런은 아무것도 받지 않는다
        assert po.words_for("main", origin_turn="") == ()
        assert po.wait_words("main", 0, origin_turn="") is False
        assert po.wait_words("main", 0, origin_turn=a.id) is True
        with pytest.raises(TurnError):
            po.words_for("main", origin_turn="t-999")

    def test_without_turns_every_word_is_the_runs(self):
        po = PostOffice()
        _say(po, "u-1", ALICE)
        _say(po, "u-2", BOB)
        assert [e.id for e in po.words_for("main", origin_turn="")] == ["u-1", "u-2"]
        assert po.wait_words("main", 0, origin_turn="") is True

    def test_another_boxs_turns_do_not_matter(self):
        po = PostOffice()
        TurnRegistry(po, "main", max_concurrent=1)
        _say(po, "u-1", ALICE)
        po.deliver(
            envelope.words(
                "u-2", ALICE, "other", "hi", turn_owner=ALICE, origin_turn=""
            )
        )
        assert [e.id for e in po.words_for("other", origin_turn="")] == ["u-2"]


class _Routes:
    """펌프의 라우팅 자리 — 받은 (글, 턴) 을 적고 받는다."""

    def __init__(self):
        self.routed: list[tuple[str, str]] = []

    def __call__(self, text, item, origin_turn):
        self.routed.append((text, origin_turn))
        return True


class _Echo:
    def echo(self, item):
        pass


@pytest.fixture
def two_turns():
    """앨리스와 밥의 열린 턴 — 둘 다 첫 말을 꺼냈다."""
    mi = MainInput(is_command=lambda t: t.startswith("/"))
    turns = TurnRegistry(mi.post, "main", max_concurrent=4)
    mi.enqueue("conn-a", "A", origin_turn="")
    mi.enqueue("conn-b", "B", origin_turn="")
    a = turns.open_next(timeout=0)[0]
    b = turns.open_next(timeout=0)[0]
    return SimpleNamespace(mi=mi, a=a.id, b=b.id)


class TestWaitInputOfATurn:
    def test_another_owners_words_do_not_wake_the_turn(self, two_turns):
        t, routes = two_turns, _Routes()
        wait = wait_for_human_words(t.mi, _Echo(), routes)
        t.mi.enqueue("conn-b", "B again", origin_turn="")
        t.mi.enqueue("conn-b", "/stop agt-1", origin_turn="")
        assert wait(0, origin_turn=t.a) is False
        # 밥의 턴의 것 — 그대로
        assert routes.routed == [] and t.mi.pending_count() == 2
        t.mi.enqueue("conn-a", "A again", origin_turn="")
        assert wait(0, origin_turn=t.a) is True

    def test_the_turns_own_command_is_routed_in_that_turn(self, two_turns):
        t, routes = two_turns, _Routes()
        wait = wait_for_human_words(t.mi, _Echo(), routes)
        t.mi.enqueue("conn-b", "/stop agt-2", origin_turn="")  # 밥의 것이 앞에 서도
        t.mi.enqueue("conn-a", "/stop agt-1", origin_turn="")
        assert wait(0, origin_turn=t.a) is False
        assert routes.routed == [("/stop agt-1", t.a)]
        assert [i["text"] for i in t.mi.snapshot()] == ["/stop agt-2"]

    def test_a_typed_line_is_judged_for_the_waiting_turn(self, two_turns):
        t, routes = two_turns, _Routes()

        def typed(timeout):
            t.mi.enqueue("conn-a", "/close q-1", origin_turn="")
            return True

        wait = wait_for_human_words(t.mi, _Echo(), routes, read_line=typed)
        assert wait(0, origin_turn=t.a) is False
        assert routes.routed == [("/close q-1", t.a)]

    def test_a_skills_wait_routes_only_its_turns_commands(self, two_turns):
        t, routes = two_turns, _Routes()
        wait = commands_during_nested_wait(t.mi, _Echo(), routes)
        t.mi.enqueue("conn-b", "/answer q-2 no", origin_turn="")
        t.mi.enqueue("conn-a", "/answer q-1 yes", origin_turn="")
        assert wait(0, origin_turn=t.a) is False
        assert routes.routed == [("/answer q-1 yes", t.a)]
        # 에이전트 안의 스킬(턴 없는 런)은 이 상자에서 아무 명령도 받지 않는다
        assert wait(0, origin_turn="") is False
        assert routes.routed == [("/answer q-1 yes", t.a)]
        assert [i["text"] for i in t.mi.snapshot()] == ["/answer q-2 no"]

    def test_a_declined_command_goes_back_as_its_owners_words(self, two_turns):
        t = two_turns
        wait = wait_for_human_words(t.mi, _Echo(), lambda text, item, turn: False)
        t.mi.enqueue("conn-a", "/tmp/x", origin_turn="")
        assert wait(0, origin_turn=t.a) is True  # 실행이 받지 않았다 — 말로 서고 깨운다
        assert [e.id for e in t.mi.post.words_for("main", origin_turn=t.a)] != []
        assert t.mi.post.words_for("main", origin_turn=t.b) == ()

    def test_the_mailbox_hands_the_turn_to_the_wait_input(self, reg):
        """제자리 대기(`Mailbox.wait`)는 사람 입력을 그 런의 턴으로 묻는다."""
        a = _next_turn_of(reg, ALICE, "u-a1")
        seen: list = []

        def wait_input(timeout, *, origin_turn):
            seen.append(origin_turn)
            return True

        mb = Mailbox(reg, "main", wait_input=wait_input)
        assert (
            mb.wait(origin_turn=a.id, stop_event=None, still_waiting=lambda: True)
            == "input"
        )
        assert seen and set(seen) == {a.id}

    def test_the_hint_is_the_asking_turns(self, two_turns):
        """StaleGuard 의 Hint 처럼 받을 턴이 정해진 말은 그 턴의 소유자의 것이다."""
        t = two_turns
        t.mi.enqueue(None, "read the WAL", nickname="dj", origin_turn=t.b)
        assert t.mi.post.words_for("main", origin_turn=t.a) == ()
        assert [e.text for e in t.mi.post.words_for("main", origin_turn=t.b)] == [
            "read the WAL"
        ]
