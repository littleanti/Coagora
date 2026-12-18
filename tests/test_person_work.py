"""F7 `+pt.15` — 턴보다 오래 사는 일은 사람의 것이다 (docs/parallel-turns/PORT_DESIGN.md F7).

`+pt.14` 는 턴이 띄운 작업·모니터를 그 턴 id 의 것으로 두었다 — 턴이 닫히면 창구가 그 턴을 곧 잊으므로 보고는 시스템
턴으로 갔다. 여기서는 그 일의 주인이 턴의 소유자(사람 — 접속 ``conn_id``·사람 주소, 또는 `SYSTEM`)다. 고정하는 것:

- 주인(`constants.work_owner`): main 의 턴에 속한 런이 띄우는 작업·모니터는 ``main:<소유자>``, 그 밖은 런의 소유자
  그대로(직렬 main 은 ``main``). 런이 그 주인을 `LoopConfig.work_owner`·`RunContext.work_owner` 로 든다.
- 배달: 그 보고와 그 턴의 체크인은 main 상자에 그 사람 앞으로(``turn_owner``) — 그의 열린 턴이 받고, 없으면 그의 다음
  턴을 연다(시스템 턴이 아니다). 창구가 잊은 턴의 체크인은 보내지 않는다.
- 같은 사람의 다음 턴이 그 일을 본다 — 꼬리(`render_tail`)·깨울 것·`harness_work_running`(StaleGuard). 다른 사람의 턴은
  보지 않는다.
- 누가 했나는 턴이다 — 확인·효과 락의 주인(`RunContext.owner`).
- 모델이 읽는 글에 턴 id 가 없다(효과 락의 겹침 표시), 덮어쓰기 거절은 다른 턴에도 맞는 말이다.
- 빚을 든 턴이 사라짐 통지를 받는다(`agent_stop.close_debts_owed_to`).
- 상한의 명령은 그 사람의 말처럼 자리를 기다리고, 기다리는 턴 수(`PostOffice.turn_counts`)에 보인다.

스레드를 띄우지 않는다(작업 프로세스 말고) — 체크인 타이머는 대역이다.
"""

from __future__ import annotations

import threading
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agent_cli import session_slots
from agent_cli.constants import person_of_work, work_owner
from agent_cli.loop import dispatch as dispatch_mod
from agent_cli.main_input import MainInput
from agent_cli.monitor.registry import MonitorRegistry
from agent_cli.post import envelope
from agent_cli.post.office import SYSTEM, PostOffice
from agent_cli.providers.capabilities import ModelCapabilities
from agent_cli.subagent import agent_stop
from agent_cli.tools import RunContext, effect_lock
from agent_cli.tools.effect import EffectKind
from agent_cli.tools.monitor_tool import MonitorTool
from agent_cli.tools.shell import ShellTool
from agent_cli.tools.write_file import _STALE_WHY
from agent_cli.turns import TurnRegistry
from agent_cli.wake import Mailbox, harness_work_running, wake_items
from tests.loop_ports import make_ports
from tests.loopkit import make_loop
from tests.mail_support import checkin_ids
from tests.monitor_delivery import RecordingDelivery
from tests.test_agents_live import make_registry
from tests.test_turn_ownership import _job_mail, _next_turn, _next_turn_of, _say
from tests.test_wait_checkin import FakeTimer
from tests.test_wake_queries_table import _workerless

ALICE, BOB = "user:alice", "user:bob"
AGENT = "agent:a"
CAPS = ModelCapabilities(
    context_window=32768, max_output_tokens=4096, supports_thinking=False
)


def _job_ids(jobs_reg, owner: str) -> list[int]:
    return [j.id for j in jobs_reg.running(owner)]


@pytest.fixture
def reg(tmp_path):
    """슬롯에 꽂은 레지스트리 — 체크인 타이머는 대역(`tests.test_turn_ownership` 의 것과 같다)."""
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
    from agent_cli.jobs import JobRegistry

    j = JobRegistry(tmp_path / "jobs")
    j.deliver = lambda *a, **k: ""
    session_slots.set_job_registry(j)
    try:
        yield j
    finally:
        j.stop_all()
        session_slots.set_job_registry(None)


# ── 주인 ────────────────────────────────────────────────────────


class TestWorkOwner:
    @pytest.mark.parametrize(
        ("owner", "turn_owner", "want"),
        [
            ("t-4", ALICE, f"main:{ALICE}"),
            ("t-4", "3fa2c0de", "main:3fa2c0de"),
            ("t-4", SYSTEM, f"main:{SYSTEM}"),
            ("t-4", "", "t-4"),  # 턴의 소유자를 모른다 — 런의 소유자 그대로
            ("main", ALICE, "main"),
            ("agent:k", ALICE, "agent:k"),
            ("harness:auditor", "", "harness:auditor"),
        ],
    )
    def test_only_a_turns_work_belongs_to_its_person(self, owner, turn_owner, want):
        assert work_owner(owner, turn_owner) == want

    @pytest.mark.parametrize(
        ("addr", "person"),
        [
            (f"main:{ALICE}", ALICE),
            (
                "main:agent:x",
                "agent:x",
            ),  # 접속 id 는 클라이언트가 주장한다 — 어떤 글자여도 사람이다
            ("main", ""),
            ("agent:k", ""),
            ("t-4", ""),
            ("", ""),
        ],
    )
    def test_the_person_of_a_work_address(self, addr, person):
        assert person_of_work(addr) == person

    def test_the_office_knows_a_turns_owner_while_it_remembers_the_turn(self):
        po = PostOffice()
        turns = TurnRegistry(po, "main", max_concurrent=2)
        _say(po, "u-1", ALICE)
        a = turns.open_next(timeout=0)[0]
        assert po.turn_owner(a.id) == ALICE
        assert po.turn_owner("t-999") == ""
        turns.close(a.id)
        assert po.turn_owner(a.id) == ""  # 가리키는 것이 없다 — 잊었다

    def test_the_registry_and_the_mailbox_name_a_runs_work_owner(self, reg):
        a = _next_turn_of(reg, ALICE, "u-a1")
        assert reg.work_owner(a.id) == f"main:{ALICE}"
        assert reg.work_owner("main") == "main"
        assert reg.work_owner("agent:k") == "agent:k"
        # 메일함은 런의 소유자(`LoopConfig.run_owner`)로 묻는다 — 제 주소는 보지 않는다(스킬 런의 메일함은 스킬의 주소다)
        assert Mailbox(reg, "main").work_owner(a.id) == f"main:{ALICE}"
        assert Mailbox(reg, "main").work_owner("main") == "main"  # 직렬 main
        assert Mailbox(reg, "skill:skill-s-1").work_owner("agent:k") == "agent:k"
        assert Mailbox(reg, "skill:skill-s-1").work_owner(a.id) == f"main:{ALICE}"
        assert Mailbox(None, "main").work_owner(a.id) == a.id  # 레지스트리 없는 포트

    def test_a_run_in_a_turn_carries_both_owners_to_its_tools(self, reg):
        """실제 루프로 — 턴의 런은 확인·락의 주인(턴)과 일의 주인(사람)을 따로 든다."""
        a = _next_turn_of(reg, ALICE, "u-a1")
        loop = make_loop(
            query="Q",
            provider=MagicMock(),
            capabilities=CAPS,
            model="m",
            ports=make_ports(owner="main"),
            origin_turn=a.id,
        )
        ctx = loop._tools._run_ctx()
        assert (ctx.owner, ctx.work_owner) == (a.id, f"main:{ALICE}")
        assert loop._config.work_owner == f"main:{ALICE}"

    def test_a_serial_run_is_unchanged(self, reg):
        loop = make_loop(
            query="Q",
            provider=MagicMock(),
            capabilities=CAPS,
            model="m",
            ports=make_ports(owner="main"),
        )
        ctx = loop._tools._run_ctx()
        assert (ctx.owner, ctx.work_owner, loop._config.work_owner) == (
            "main",
            "main",
            "main",
        )

    def test_a_run_context_without_a_work_owner_uses_its_owner(self):
        assert RunContext(owner="agent:k").work_owner == "agent:k"
        assert RunContext().work_owner == "main"
        assert RunContext(owner="t-4", work_owner="main:x").work_owner == "main:x"


# ── 도구가 띄우는 일 ────────────────────────────────────────────


class TestToolsStartPersonsWork:
    def test_a_background_job_belongs_to_the_person(self, jobs):
        ctx = RunContext(owner="t-4", work_owner=f"main:{ALICE}")
        r = ShellTool()._run({"command": "sleep 30", "background": True}, ctx=ctx)
        assert r.success, r.error
        assert _job_ids(jobs, f"main:{ALICE}") == [1]
        assert jobs.running("t-4") == []

    def test_a_leftover_process_is_adopted_by_the_person(self, jobs):
        ctx = RunContext(owner="t-4", work_owner=f"main:{ALICE}")
        r = ShellTool()._run({"command": "sleep 30 > /dev/null 2>&1 &"}, ctx=ctx)
        assert r.success, r.error
        assert _job_ids(jobs, f"main:{ALICE}") == [1]

    def test_a_monitor_belongs_to_the_person(self, tmp_path):
        mons = MonitorRegistry()
        mons.stop()
        mons.deliver = RecordingDelivery()
        session_slots.set_monitor_registry(mons)
        try:
            log = tmp_path / "w.log"
            log.write_text("")
            res = MonitorTool().run(
                {"mode": "add", "file": str(log), "pattern": "X"},
                ctx=RunContext(owner="t-4", work_owner=f"main:{ALICE}"),
            )
            assert res.success, res.error
            assert [m.owner for m in mons.list_all()] == [f"main:{ALICE}"]
        finally:
            session_slots.set_monitor_registry(None)
            mons.stop()


class TestASkillsWorkIsItsCallers:
    """스킬 런의 메일함은 그 스킬의 주소(``skill:<scope>``)지만 그 런이 띄운 작업·모니터는 호출자의 것이다(포트의 주인 —
    `SkillLoop.make_ports`) — 보고가 호출자에게 간다: 직렬 main, 상주 ``agent:p``, main 의 턴이면 그 사람."""

    @pytest.mark.parametrize(
        ("caller", "in_turn", "want"),
        [
            ("main", False, "main"),
            ("agent:p", False, "agent:p"),
            ("main", True, f"main:{ALICE}"),
        ],
    )
    def test_a_skill_runs_job_and_monitor_report_to_its_caller(
        self, reg, tmp_path, caller, in_turn, want
    ):
        from agent_cli.jobs import JobRegistry
        from agent_cli.skills.executor import SkillLoop

        _workerless(reg, "p")
        turn = _next_turn_of(reg, ALICE, "u-a1") if in_turn else None
        reported = threading.Event()
        job_reports: list[str] = []

        def deliver(addr, **kw):
            job_reports.append(addr)
            try:
                return reg.deliver(addr, **kw)
            finally:
                reported.set()

        jobs_reg = JobRegistry(tmp_path / "jobs")
        jobs_reg.deliver = deliver
        mons = MonitorRegistry()
        mons.stop()
        mons.deliver = RecordingDelivery()
        session_slots.set_job_registry(jobs_reg)
        session_slots.set_monitor_registry(mons)
        try:
            loop = make_loop(
                query="Q",
                provider=MagicMock(),
                capabilities=CAPS,
                model="m",
                ports=SkillLoop.make_ports(
                    agent_registry=reg,
                    owner=caller,
                    address="skill:skill-s-0001",
                    name="s",
                ),
                origin_turn=turn.id if turn is not None else "",
            )
            ctx = loop._tools._run_ctx()
            res = ShellTool()._run({"command": "true", "background": True}, ctx=ctx)
            assert res.success, res.error
            log = tmp_path / "w.log"
            log.write_text("")
            res = MonitorTool().run(
                {"mode": "add", "file": str(log), "pattern": "X"}, ctx=ctx
            )
            assert res.success, res.error
            mons.tick(time.time())  # 첫 관측이 커서를 끝에 둔다
            log.write_text("X\n")
            mons.tick(time.time())
            assert reported.wait(10), "the job never reported"
            assert [j.owner for j in jobs_reg.started_since(0)] == [want]
            assert job_reports == [want]
            assert [m.owner for m in mons.list_all()] in ([want], [])
            assert mons.deliver.addrs == [want]
            box = "agent:p" if caller == "agent:p" else "main"
            report = [
                e for e in reg._post.queued(box) if e.payload.get("kind") == "job"
            ]
            assert len(report) == 1
            assert report[0].turn_owner == (ALICE if in_turn else "")
        finally:
            session_slots.set_job_registry(None)
            session_slots.set_monitor_registry(None)
            jobs_reg.stop_all()
            mons.stop()


# ── 배달 ────────────────────────────────────────────────────────


class TestReportsGoToThePerson:
    def test_a_report_outliving_the_turn_opens_the_persons_next_turn(self, reg):
        a = _next_turn_of(reg, ALICE, "u-a1")
        reg._post.close_turn(a.id)
        _say(reg._post, "u-b1", BOB)
        assert (
            reg.deliver(f"main:{ALICE}", mail=_job_mail(), text="done", author="job")
            == ""
        )
        report = reg._post.queued("main")[-1]
        assert (report.turn_owner, report.origin_turn) == (ALICE, "")
        b = _next_turn(reg._post)
        a2 = _next_turn(reg._post)
        assert (b.owner, a2.owner) == (BOB, ALICE)  # 시스템 턴이 아니다

    def test_a_system_turns_work_reports_to_the_system_turn(self, reg):
        assert (
            reg.deliver(f"main:{SYSTEM}", mail=_job_mail(), text="done", author="job")
            == ""
        )
        assert _next_turn(reg._post).owner == SYSTEM

    def test_a_finished_job_reports_through_the_registry_to_the_person(
        self, reg, tmp_path
    ):
        """실제 작업으로 — 끝난 작업의 보고가 사람 주소로 레지스트리를 지나 그 사람의 다음 턴을 연다."""
        from agent_cli.jobs import JobRegistry

        jobs_reg = JobRegistry(tmp_path / "jobs")
        jobs_reg.deliver = reg.deliver
        session_slots.set_job_registry(jobs_reg)
        try:
            jobs_reg.start("true", owner=f"main:{ALICE}")
            end = time.monotonic() + 20
            while not reg._post.queued("main") and time.monotonic() < end:
                time.sleep(0.01)
            (env,) = reg._post.queued("main")
            assert (env.turn_owner, env.origin_turn) == (ALICE, "")
            assert _next_turn(reg._post).owner == ALICE
        finally:
            jobs_reg.stop_all()
            session_slots.set_job_registry(None)

    def test_a_checkin_for_a_forgotten_turn_is_not_sent(self, reg, jobs):
        a = _next_turn_of(reg, ALICE, "u-a1")
        jobs.start("sleep 30", owner=f"main:{ALICE}")
        assert reg.arm_checkin(a.id, checkin_ids(a.id, reg)) == 300
        reg._post.close_turn(a.id)  # 펌프의 닫기보다 먼저 타이머가 발화한 경우
        assert reg.fire_checkin(a.id) == ""
        assert reg._post.queued("main") == ()

    def test_a_serial_checkin_still_goes_to_main(self, reg, jobs):
        jobs.start("sleep 30", owner="main")
        assert reg.arm_checkin("main", checkin_ids("main", reg)) == 300
        assert "still running" in reg.fire_checkin("main")
        (env,) = reg._post.queued("main")
        assert (env.turn_owner, env.origin_turn) == ("", "")


# ── 같은 사람의 다음 턴이 본다 ──────────────────────────────────


class TestTheNextTurnSeesThePersonsWork:
    @pytest.fixture
    def turns(self, reg, jobs):
        a = _next_turn_of(reg, ALICE, "u-a1")
        jobs.start("sleep 30", owner=reg.work_owner(a.id))
        reg._post.close_turn(a.id)
        a2 = _next_turn_of(reg, ALICE, "u-a2")
        b = _next_turn_of(reg, BOB, "u-b1")
        return SimpleNamespace(a2=a2.id, b=b.id)

    def test_wake_items_and_wake_sources(self, reg, turns):
        names = [n for n, _ in wake_items(turns.a2, agents=reg, with_schedule=False)]
        assert names == ["job:1"]
        assert wake_items(turns.b, agents=reg, with_schedule=False) == []
        mb = Mailbox(reg, "main")
        assert mb.wake_sources(turns.a2) == ["job #1 (`sleep 30`)"]
        assert mb.wake_sources(turns.b) == []

    def test_the_checkin_lists_the_persons_job(self, reg, turns):
        assert checkin_ids(turns.a2, reg) == frozenset({"job:1"})
        assert checkin_ids(turns.b, reg) == frozenset()

    def test_harness_work_running_by_the_runs_work_owner(self, reg, turns):
        assert harness_work_running(reg.work_owner(turns.a2)) is True
        assert harness_work_running(reg.work_owner(turns.b)) is False

    def test_the_tail_lists_the_persons_job(self, reg, turns, monkeypatch):
        from agent_cli.loop import llm as llm_mod
        from agent_cli.loop.ledger import Ledger

        captured: dict = {}

        def fake_build(**kw):
            captured.update(kw)
            return ""

        monkeypatch.setattr(
            "agent_cli.prompts.session_state.build_session_state", fake_build
        )
        for turn, want in ((turns.a2, True), (turns.b, False)):
            loop = make_loop(
                query="Q",
                provider=MagicMock(),
                capabilities=CAPS,
                model="m",
                ports=make_ports(owner="main"),
                origin_turn=turn,
            )
            caller = SimpleNamespace(
                cfg=loop._config,
                ctx=None,
                state=SimpleNamespace(turn=1, segment_turn0=0, ledger=Ledger()),
                _compaction_armed=set(),
            )
            llm_mod.LLMCaller._build_session_state(caller, 1000)
            assert ("job #1" in captured["jobs"]) is want

    def test_the_stale_guard_asks_by_the_work_owner(self, monkeypatch):
        """StaleGuard 의 "도는 하니스 일" 은 런이 띄우는 일의 주인으로 묻는다(턴 id 가 아니다)."""
        asked: list[str] = []
        monkeypatch.setattr(
            dispatch_mod, "harness_work_running", lambda o: asked.append(o) or True
        )
        monkeypatch.setattr(dispatch_mod, "stale_turn_pairs", lambda records: [])
        seen: dict = {}

        def observe(pairs, *, turn, work_running):
            seen["work_running"] = work_running
            return False

        me = SimpleNamespace(
            ctx=SimpleNamespace(records_since=lambda start: []),
            stale_guard=SimpleNamespace(observe=observe, last_turn_stale=False),
            cfg=SimpleNamespace(run_owner="t-4", work_owner=f"main:{ALICE}"),
            state=SimpleNamespace(turn=3),
            _stale_shown=False,
        )
        assert dispatch_mod.TurnDispatcher._watch_stale(me, 0) is False
        assert asked == [f"main:{ALICE}"] and seen["work_running"] is True


# ── 모델이 읽는 글 ───────────────────────────────────────────────


class TestWhatTheModelReads:
    @pytest.mark.parametrize(
        ("holder", "reader", "label"),
        [
            ("t-1", "t-2", "`shell` (another turn of main)"),
            ("t-1", "t-1", "`shell` (main)"),
            ("t-1", "agent:k", "`shell` (main)"),
            ("t-1", "main", "`shell` (main)"),
            ("main", "t-2", "`shell` (main)"),
            ("agent:k", "t-2", "`shell` (agent:k)"),
            ("agent:k", "agent:j", "`shell` (agent:k)"),
        ],
    )
    def test_a_lock_holder_is_never_shown_as_a_turn_id(self, holder, reader, label):
        hold = effect_lock.Hold(
            mode="X",
            key="",
            tool="shell",
            owner=holder,
            kind=EffectKind.SHELL,
            stopped=None,
        )
        assert hold.label_for(reader) == label

    def test_a_read_overlapped_by_another_turns_shell_says_so(
        self, tmp_path, monkeypatch
    ):
        from tests.test_effect_lock import SH, R, _holding

        monkeypatch.chdir(tmp_path)
        effect_lock.set_scope("conflict")
        x = _holding(SH, tool="shell", owner="t-1")
        r = _holding(R, owner="t-2")
        mine = _holding(R, owner="t-1")
        r.finish()
        mine.finish()
        x.finish()
        assert r.handle.overlap == "`shell` (another turn of main)"
        assert mine.handle.overlap == "`shell` (main)"
        # 쓰는 쪽이 늦게 들어와도 같다 — 읽는 쪽의 눈으로 적는다
        r2 = _holding(R, owner="agent:k")
        x2 = _holding(SH, tool="shell", owner="t-3")
        x2.finish()
        r2.finish()
        assert r2.handle.overlap == "`shell` (main)"
        # 읽는 쪽이 턴이면 늦게 든 다른 턴의 셸은 "another turn" 이다(쓰는 쪽의 눈이 아니다)
        r3 = _holding(R, owner="t-2")
        x3 = _holding(SH, tool="shell", owner="t-4")
        x3.finish()
        r3.finish()
        assert r3.handle.overlap == "`shell` (another turn of main)"

    def test_the_overwrite_refusal_fits_another_turn_and_an_agent(self):
        why = _STALE_WHY["blind"]
        assert "another agent" not in why
        assert why.endswith(
            "since you started, other work in this session wrote it or ran a "
            "command that may have changed it"
        )


# ── 사라짐 통지 ─────────────────────────────────────────────────


class TestRequesterGoneGoesToTheTurnHoldingTheDebt:
    def test_the_notice_goes_to_the_turn_that_holds_the_request(self, reg):
        _workerless(reg, "a")
        b = _next_turn_of(reg, BOB, "u-b1")
        reg.message_to_main("a", "which file?", expects_reply=True)
        s = _next_turn(reg._post)  # 에이전트의 요청은 시스템 턴이 든다
        (row,) = reg._post.owed_by("main", origin_turn=s.id)
        agent_stop.close_debts_owed_to(reg, reg.get("a"), "a")
        assert reg.absorb_main(b.id) == []
        (got,) = reg.absorb_main(s.id)
        assert got["mail"]["notice"] is True and row.rid in got["mail"]["output"]

    def test_serially_the_notice_carries_no_turn(self, reg):
        _workerless(reg, "a")
        reg.message_to_main("a", "which file?", expects_reply=True)
        (env,) = reg._post.queued("main")
        reg._post.next_run("main", timeout=0)  # 직렬 main 이 요청을 든다
        agent_stop.close_debts_owed_to(reg, reg.get("a"), "a")
        notices = [e for e in reg._post.queued("main") if e.id != env.id]
        assert [e.origin_turn for e in notices] == [""]


# ── 상한의 명령 ─────────────────────────────────────────────────


class TestCommandsAtTheLimit:
    def test_another_persons_command_waits_for_a_slot_and_is_counted(self):
        mi = MainInput(is_command=lambda text: text.startswith("/"))
        turns = TurnRegistry(mi.post, "main", max_concurrent=1)
        assert mi.post.turn_counts("main") == (0, 0, 0)
        mi.enqueue("conn-a", "TASK-A", origin_turn="")
        a, _ = mi.wait_to_open_turn(turns, timeout=0)
        mi.enqueue("conn-b", "/status", origin_turn="")
        mi.enqueue(
            "conn-a", "/status", origin_turn=""
        )  # A 의 열린 턴이 받는다 — 기다리지 않는다
        assert mi.post.turn_counts("main") == (1, 1, 1)
        assert mi.wait_to_open_turn(turns, timeout=0) is None  # 자리가 없다
        mi.close_turn(turns, a.id)
        _, opened = mi.wait_to_open_turn(turns, timeout=0)
        assert opened["message"]["text"] == "/status"
        assert opened["message"]["command"] is True

    def test_counts_are_none_for_a_box_without_turns(self):
        mi = MainInput()
        mi.enqueue("conn-a", "hi", origin_turn="")
        assert mi.post.turn_counts("main") is None

    def test_waiting_turns_count_owners_not_envelopes(self):
        po = PostOffice()
        turns = TurnRegistry(po, "main", max_concurrent=1)
        _say(po, "u-1", ALICE)
        turns.open_next(timeout=0)
        _say(po, "u-2", BOB)
        _say(po, "u-3", BOB)
        po.deliver(
            replace(envelope.system("m-4", "job", "main", "done"), turn_owner="conn-c")
        )
        po.deliver(envelope.system("m-5", "schedule", "main", "tick"))
        assert po.turn_counts("main") == (1, 3, 1)  # 밥·conn-c·시스템
        assert po.waiting_owners("main") == (BOB, "conn-c", SYSTEM)  # 도착 순

    def test_quiet_mail_is_not_a_waiting_turn(self):
        """깨우지 않는 우편("Stop everything" 의 회신 — ``wakes`` 거짓)은 턴을 열지 않으므로 기다리는 턴이 아니다 — 다음
        런이 함께 읽는다."""
        po = PostOffice()
        TurnRegistry(po, "main", max_concurrent=1)
        po.deliver(
            replace(
                envelope.reply(
                    "m-1", "agent:a", "main", "stopped", re="r-1", wakes=False
                ),
                turn_owner=BOB,
            )
        )
        po.deliver(
            envelope.reply("m-2", "agent:a", "main", "stopped", re="r-2", wakes=False)
        )
        assert po.turn_counts("main") == (0, 0, 0)
        po.deliver(envelope.system("m-3", "job", "main", "done"))
        assert po.turn_counts("main") == (0, 1, 0)

    def test_closing_a_turn_announces_the_change(self):
        changes: list[int] = []
        mi = MainInput(on_change=lambda: changes.append(1))
        turns = TurnRegistry(mi.post, "main", max_concurrent=2)
        mi.enqueue("conn-a", "hi", origin_turn="")
        a, _ = mi.wait_to_open_turn(turns, timeout=0)
        before = len(changes)
        mi.close_turn(turns, a.id)
        assert len(changes) == before + 1
        assert mi.post.turns() == ()
