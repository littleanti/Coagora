"""세션 펌프 — run(텍스트 UI) 과 web 이 **같은 루프**를 돈다 (docs/pump/DESIGN.md).

main 상자에서 런을 열 것을 꺼내(줄 선 첫 깨우는 봉투 하나 — 사람의 말이든 메일이든 도착 순서) → 라우팅 → 런 → 런 종료 처리 → 정지 판정.
호스트가 꽂는 것은 둘뿐이다:

- :class:`LifetimePolicy` — "왜 살아 있는가". run 은 큐·에이전트·모니터·예약이
  전부 조용하면 끝나고(:class:`QuietPolicy`), web 은 SHUTDOWN 까지 산다
  (:class:`ForeverPolicy`).
- :class:`PumpSurface` — 표면이 다른 것 전부(유휴/바쁨 신호, 에코, 중단 핸들,
  명령 라우팅, 런 시작 알림, 런 결과·실패 처리).

종전엔 ``main._run_message_pump``(run, ~65줄) 와 ``web._worker_loop``(~200줄)
두 벌이었고, 수명 정책이 run 에만 있어 ``--result-file`` 이 펌프 뒤에 써지는
구멍(v10.31.2)과 모니터·예약이 붙을 때마다 두 곳을 고치는 비대칭(v10.32.1)이
여기서 나왔다. 스레드는 호스트가 정한다 — run 은 메인 스레드, web 은 워커.

액터는 둘이다: :class:`MainActor` 는 한 번에 런 하나(직렬 — 기본), :class:`TurnsActor` 는 main 상자의 턴을 상한까지
함께 연다(병렬 턴, docs/parallel-turns/PORT_DESIGN.md F7). 턴마다 스레드 하나가 그 턴의 런을 돌리고 끝 정리를 한다 —
런을 여는 판정·런·끝 정리는 같은 코드이고, 다른 것은 런의 턴(``origin_turn``)과 정지 플래그와 감사 시점뿐이다.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from agent_cli.actor import RunEnd, run_actor
from agent_cli.context.manager import origin_turn_scope
from agent_cli.main_input import MAIN, MainInput
from agent_cli.subagent import agent_stop
from agent_cli.tools.result import ToolResult
from agent_cli.turns import SYSTEM, Turn, TurnRegistry


class LifetimePolicy(Protocol):
    """펌프가 언제 끝나는가."""

    #: 큐 대기 타임아웃. None 이면 아이템이 올 때까지 막고 ``should_stop`` 은
    #: 불리지 않는다(끝은 SHUTDOWN 뿐).
    poll_secs: float | None

    def should_stop(self) -> bool: ...


class ForeverPolicy:
    """web: 다음 메시지를 영원히 기다린다 — 끝은 서버 종료(SHUTDOWN)."""

    poll_secs: float | None = None

    def should_stop(self) -> bool:
        return False


class QuietPolicy:
    """run: main 앞 사람의 말·에이전트·모니터·예약이 전부 조용하면 끝난다.

    판정은 web 과 같은 하나(``runtime.session_has_live_work``). 모니터나 예약만 남아 기다릴 땐
    ``on_wait("monitors"|"harness"|"schedules")`` 로 **한 번** 알린다 — 조용히 기다리면
    멈춘 것처럼 보인다(예약은 기한이 없어 Ctrl-C 까지, 모니터는 deadline 까지
    — v10.34.0 전엔 모니터 대기는 알리지 않는 비대칭이 있었다).
    """

    def __init__(
        self,
        *,
        main_input: MainInput,
        agent_registry,
        monitors=None,
        schedules=None,
        harness=None,
        jobs=None,
        on_wait: Callable[[str], None] | None = None,
        poll_secs: float = 0.5,
    ):
        self.main_input = main_input
        self.agent_registry = agent_registry
        self.monitors = monitors
        self.schedules = schedules
        self.harness = harness  # v10.42.0: 진행 중 감사는 결과 배달까지 기다린다
        self.jobs = jobs  # v10.47.0: 돌고 있는 백그라운드 작업은 종료 통지까지
        self.on_wait = on_wait
        self.poll_secs: float | None = poll_secs
        self._announced: str | None = None  # 지금 알린 대기의 종류

    def should_stop(self) -> bool:
        from agent_cli.runtime import session_has_live_work, session_is_busy

        post = self.main_input.post
        # main 상자·에이전트에 일이 있으면 기다림이 아니다 — 알리지 않는다(같은 판정의 앞 두 항)
        if session_is_busy(post=post, agent_registry=self.agent_registry):
            self._announced = None
            return False
        if not session_has_live_work(
            post=post,
            agent_registry=self.agent_registry,
            monitors=self.monitors,
            schedules=self.schedules,
            harness=self.harness,
            jobs=self.jobs,
        ):
            self._announced = None
            return True
        # 모니터/감사/예약만 남았다 — 종류가 바뀔 때마다 한 번씩 알린다.
        if self.jobs is not None and self.jobs.has_active_work():
            kind = "jobs"
        elif self.monitors is not None and self.monitors.has_active_work():
            kind = "monitors"
        elif self.harness is not None and self.harness.in_flight:
            kind = "harness"
        elif self.agent_registry.open_human_questions():
            kind = "questions"
        else:
            kind = "schedules"
        if self._announced != kind:
            self._announced = kind
            if self.on_wait is not None:
                self.on_wait(kind)
        return False


class PumpSurface(Protocol):
    """호스트 표면 — 펌프가 사람/프런트에 알리거나 호스트 정책을 묻는 자리."""

    #: `MainLoop.graceful_interrupt` — web True(Stop 버튼), run False(Ctrl-C)
    graceful_interrupt: bool

    def idle(self) -> None:
        """런을 열 것을 기다리기 직전 — web 은 전송 버튼을 연다."""

    def busy(self) -> None:
        """아이템을 받아 런을 열기 직전."""

    def echo(self, item: dict) -> None:
        """사람의 말로 연 차례를 화면에 — web 은 말풍선. 메일이 연 런은 부르지 않는다(관찰 줄이 말한다)."""

    def turn_began(self, turn: Turn, opened: dict, stop: threading.Event) -> None:
        """병렬 턴 하나가 그 턴의 스레드에서 시작한다(``opened`` 는 그 턴을 연 흡수 항목, ``stop`` 은 그 턴만의 정지 플래그
        — `agent_stop.LinkedStop`) — web 은 그 스레드의 출력을 턴 하나의 묶음(렌더러 스코프)에 담고, 그 턴을 턴 목록과
        턴 하나의 정지(``/api/turn/{id}/stop``)에 건다. 직렬 펌프는 부르지 않는다."""

    def person_name(self, owner: str) -> str:
        """턴의 소유자(사람)의 이름 — 대화의 ``[이름]:`` 과 같은 것, 모르면 "". 모델이 읽는다(``## Your turn``)."""

    def turn_ended(self, turn: Turn) -> None:
        """그 턴의 스레드에서 턴의 일이 끝났다(턴을 닫기 직전) — `turn_began` 의 짝. 어떻게 끝나든 부른다."""

    def bind_stop(self, event: threading.Event | None) -> None:
        """■·Ctrl+C 가 세울 중단 핸들을 표면에 건다(None = 해제) — 직렬은 그 런의 것, 병렬 턴은 방의 것."""

    def bound_stop(self) -> threading.Event | None:
        """지금 건 중단 핸들(없으면 None) — 읽기만 한다."""

    def route(
        self,
        text: str,
        *,
        item: dict | None = None,
        stop: threading.Event | None,
        origin_turn: str,
    ) -> bool:
        """명령을 처리하고 True — 런을 열지 않는다. 들어올 때 명령으로 표시된 말(`MainInput` 항목의 ``command``)만
        온다. 거짓이면 실행이 받지 않았다(문과 실행 사이에 같은 이름의 경로가 생겼다 — `looks_like_slash_command` 의
        규칙 2) — 부르는 쪽은 그 말을 사람의 말로 다룬다. ``item`` 은 그
        글을 실어 온 사람의 말 항목(``{text, nickname, media, …}``, 없으면 None — 터미널 줄) — 그 말에 딸린 것(이미지)은
        그 말이 가는 곳으로 간다 (v10.149.3). ``stop``·``origin_turn`` 은 그 명령을 받은 런의 정지 플래그와 턴(턴 없는
        런은 "") — 명령이 띄우는 런(`/skill`·`@agent`)이 그것으로 멈추고 그 턴에 속한다."""

    def run_starting(self, start: Any) -> None:
        """런을 열기 직전 — 런 바로 앞, 같은 try 안이라 예외는 ``run_failed`` 로 간다. web 은 못 보는 모델에 이미지가
        온 것을 알리고, run 은 할 일이 없다(부트에서 막았다, ``_require_vision``)."""

    def run_ended(self, result: Any) -> None:
        """런이 끝났다(ToolResult) — run 은 ``--result-file``. 그 런이 무엇이었는지는 결과가 든 사람의 요청 번호
        (``human_requests``)가 말한다: argv 질의의 번호가 있으면 그 답, 비었으면 깨우기 런."""

    def run_failed(self, exc: Exception) -> bool:
        """런이 예외로 죽었다. True = 삼키고 계속(web), False = 전파(run)."""


@dataclass(frozen=True, kw_only=True)
class PumpDeps:
    """세션 수명 객체 — 한 번 조립해 펌프에 준다."""

    main_input: MainInput
    agent_registry: Any
    #: main 루프의 종류(`runtime.MainLoop`) — ``start(item, stop_event)`` 로 시작을 짓고 ``run(start)`` 으로 돈다
    main: Any
    surface: PumpSurface
    policy: LifetimePolicy
    #: 세션 감사자 (v10.42.0, `runtime.SessionAuditor`) — main 의 사용자 런이
    #: 끝날 때마다 그 런의 history 구간을 감사 요청으로 보낸다. None = 꺼짐.
    auditor: Any = None
    #: 한가한 동안 터미널에서 친 한 줄을 main 앞에 넣는 법 ``(timeout) -> bool | None`` — run 만(6c,
    #: `main.read_terminal_line`, 읽지 않았으면 None). 넣은 줄은 이 차례의 `take` 가 꺼낸다(명령이면 `open` 이 라우팅).
    read_terminal: Callable[[float], bool | None] | None = None


class MainActor:
    """main 의 액터 (`actor.run_actor`) — main 상자에서 런을 열 것(줄 선 첫 깨우는 봉투 하나, 도착 순서)을 꺼내, 명령이면
    그 자리에서 라우팅하고 아니면 런을 돌린다. 수명은 세션이다 — 정책(`LifetimePolicy`)이 끝을 정하거나 상자가 닫힌다.

    런의 예외는 표면이 정한다(`run_failed`) — web 은 삼키고 `ended` 가 ``crashed`` 로 끝 정리를 한다, run 은
    전파한다(정리 없음)."""

    def __init__(self, deps: PumpDeps):
        self.deps = deps
        #: 지금 런의 정지 플래그(한가하면 None) — 런 도중 라우팅한 명령이 같은 것으로 멈춘다
        self._stop: threading.Event | None = None
        #: 지금 런이 시작할 때의 다음 서수 — 그 런이 기록한 레코드를 가른다(`ended`)
        self._run_from = 0

    def _bind_stop(self, event: threading.Event | None) -> None:
        """이 런의 정지 플래그를 건다(None = 해제) — 표면(■·Ctrl+C 가 세운다)과 main 상자(닫기가 세운다,
        `MainInput.close`) 둘에. 정지를 세우는 쪽이 어느 것이든 같은 플래그다."""
        self._stop = event
        self.deps.surface.bind_stop(event)
        self.deps.main_input.bind_stop(event)

    def route(self, text: str, item: dict | None, origin_turn: str) -> bool:
        """런 **도중** 주입된 아이템의 라우팅(``LoopPorts.route_message``) — 표면의 명령 라우팅 그대로, 그 런의 정지
        플래그로. 직렬의 런은 턴이 없다."""
        return self.deps.surface.route(
            text, item=item, stop=self._stop, origin_turn=origin_turn
        )

    def run(self) -> None:
        """``KeyboardInterrupt`` 는 잡지 않는다 — 호출자 정책(run 은 중단 안내,
        web 은 uvicorn 이 받는다)."""
        run_actor(self)

    # ── `actor.Actor` ───────────────────────────────

    @property
    def poll_secs(self) -> float | None:
        return self.deps.policy.poll_secs

    def should_stop(self) -> bool:
        return self.deps.policy.should_stop()

    def idle(self) -> None:
        self.deps.surface.idle()

    def take(self, timeout: float | None):
        """사람의 말과 메일이 같은 상자·같은 조건변수 — 판정과 대기가 한 락이라 그 사이 온 것을 놓치지 않는다. 런을 연
        봉투 하나(도착 순서 — ``{"message": 항목}`` 또는 ``{"mail": …}``), `CLOSED`, 또는 None(시한 — 한가함은 그대로:
        끄면 그 사이 온 메일이 "바쁨" 으로 보인다). 터미널을 읽는 표면(run)이면 시한의 반은 터미널, 반은 상자다 —
        읽지 않았으면(터미널 아님·프롬프트가 쥠) 다 상자다."""
        read = self.deps.read_terminal
        if read is not None and timeout is not None and read(timeout / 2) is not None:
            timeout = timeout / 2
        return self.deps.main_input.wait_to_open(timeout=timeout)

    def open(self, got):
        """그 차례의 시작 — 사람의 말이 열었으면 말풍선을 내고, 명령(들어올 때의 표시)이면 그 자리에서 라우팅하고
        None(런을 열지 않는다). 실행이 받지 않은 명령은 사람의 말로 런을 연다. 메일이 열었으면 그 메일이 런의 첫
        입력이다(`MainLoop.start`)."""
        d = self.deps
        item = got.get("message")  # 사람의 말이 열었을 때만
        d.surface.busy()
        if item is not None:
            d.surface.echo(item)
        stop_event = threading.Event()
        self._bind_stop(stop_event)
        start = d.main.start(got, stop_event, "")
        if item is None or not item.get("command"):
            return start
        # 명령의 라우팅도 런과 같은 보호 안 — 그 예외도 `run_failed` 로 간다(web 은 알리고 계속)
        try:
            routed = d.surface.route(
                start.query, item=item, stop=stop_event, origin_turn=""
            )
        except Exception as exc:
            try:
                if not d.surface.run_failed(exc):
                    raise
            finally:
                self._bind_stop(None)
            return None
        if routed:
            self._bind_stop(None)
            return None
        return start

    def run_start(self, start) -> RunEnd:
        """런 하나 — 그 끝의 사실(`RunEnd`). 런의 예외는 표면이 정한다(`run_failed`): web 은 삼켜 ``crashed`` 로
        돌려주고(끝 정리는 `ended` 가 한다), run 은 전파한다 — 전파하는 길은 여기서 중단 핸들을 푼다(프로세스가 끝난다,
        정리 없이 — 세션 종료 길)."""
        self._run_from = _next_ordinal(self.deps.main)
        try:
            return self._run(start)
        except Exception:
            self._bind_stop(None)
            raise

    def _run(self, start) -> RunEnd:
        """런 하나 — 그 끝의 사실. 표면이 삼킨 예외는 ``crashed``, 삼키지 않은 것은 전파한다."""
        d = self.deps
        try:
            d.surface.run_starting(start)
            result = d.main.run(start)
        except Exception as exc:
            if not d.surface.run_failed(exc):
                raise
            return RunEnd.crashed(exc)
        stop = getattr(start, "stop_event", None)
        return RunEnd.of(result, stopped=bool(stop is not None and stop.is_set()))

    def _settle(
        self,
        end: RunEnd,
        *,
        records: list[dict],
        origin_turn: str,
        stop: threading.Event | None,
        audit,
    ) -> None:
        """런 끝 정리 — 빚 정리·감사(``audit(결과)``)·표면의 런 끝, 한 보호 안(예외는 `run_failed`). ``records`` 는 그
        런이 기록한 레코드(정지·답 없음 회신이 마지막 호출·생각을 뜬다), ``origin_turn`` 은 그 런의 턴 — 그 턴이 든 빚만
        정리한다. ``stop`` 은 그 런의 정지 플래그 — 멈춘 런의 정지 회신이 받는 쪽을 깨우는가를 그것이 정한다("Stop
        everything" 이 세운 플래그면 깨우지 않는다 — `AgentRegistry.quiet_stops`)."""
        d = self.deps
        result = end.result
        if end.outcome == "crashed":
            exc = end.error
            result = ToolResult(
                False, error=f"internal error: {type(exc).__name__}: {exc}"
            )
        try:
            from agent_cli.runtime import main_run_ended

            stopped = end.outcome == "stopped"
            if stopped:
                # 멈춘 런의 빚에 정지 회신 — 그 런의 마지막 호출·생각을 싣는다(레지스트리가)
                d.agent_registry.answer_main_debts_as_stopped(
                    records, origin_turn=origin_turn, stop=stop
                )
            # 실패한 런(턴 상한·LLM 오류)은 그 사유를 — 답 없음 회신의 머리에 원인 한 줄
            failed = (
                {
                    "success": False,
                    "error": str(getattr(result, "error", "") or ""),
                }
                if end.outcome in ("failed", "crashed")
                else {}
            )
            main_run_ended(
                d.agent_registry,
                agent_stop.run_activity(records),
                stopped=stopped,
                origin_turn=origin_turn,
                **failed,
            )
            audit(result)
            d.surface.run_ended(result)
        except Exception as exc:
            if not d.surface.run_failed(exc):
                raise

    def ended(self, start, end: RunEnd) -> bool:
        """런 끝 정리 — 빚 정리·감사·표면의 런 끝, 같은 보호 안(예외는 `run_failed`). 끝나면 중단 핸들을 푼다.
        main 의 수명은 세션이다 — 런 하나로 끝나지 않는다.

        사람이 멈춘 런(``stopped`` — ■·Stop everything)은 에이전트의 ■ 처럼 빚진 상대 모두에게 정지 회신을 보낸다(그
        런의 마지막 호출·생각을 실어). 보통의 끝·실패한 런·예외로 끝난 런(``crashed`` — 표면이 삼킨 것)은 남은 빚마다
        "답하지 않았다" 회신으로 정리한다(실패면 원인 한 줄을 머리에) — 에이전트와 같다, 빚을 다음 런으로 떠넘기지 않는다.

        세션 종료로 끝난 런(``session_end`` — main 상자가 닫혀 정지가 선 런, 5e1)은 정리하지 않는다: 정지·답 없음
        회신도, 체크인도, 감사·표면의 런 끝도 없다. 줄과 든 봉투는 그대로 — 우편은 프로세스와 함께 사라진다(재시작은
        우편을 올리지 않는다, 5c-0). 중단 핸들만 푼다."""
        d = self.deps
        if end.outcome == "session_end":
            self._bind_stop(None)
            return False
        ctx = getattr(d.main, "ctx", None)
        records = ctx.records_since(self._run_from) if ctx is not None else []
        try:
            # 감사 커서는 모든 런이 앞당긴다 — 예외 런의 레코드가 다음 감사 구간에 섞이지 않게
            self._settle(
                end,
                records=records,
                origin_turn="",
                stop=getattr(start, "stop_event", None),
                audit=d.auditor.run_ended if d.auditor is not None else _no_audit,
            )
        finally:
            self._bind_stop(None)
        return False


class TurnsActor(MainActor):
    """병렬 턴의 main 액터 (F7) — main 상자의 턴(`turns.TurnRegistry`)을 ``max_concurrent`` 개까지 함께 연다. 펌프
    스레드는 턴을 열기만 하고(어느 열린 턴에도 가지 않는 첫 깨우는 봉투 — 그 소유자의 턴), 턴마다 스레드 하나가 그 턴의
    일을 한다: 명령이면 그 턴 안에서 라우팅하고, 아니면 런(`Start.origin_turn` = 턴 id)을 돌리고 끝 정리를 한 뒤, 어떻게
    끝나든 턴을 닫는다. 그 스레드의 기록은 그 턴의 것이다(`origin_turn_scope` — 레코드의 턴, 컨텍스트의 턴 칸).

    정지: 턴마다 자기 플래그가 있고(엔진이 스스로 세우는 정지 — StaleGuard 의 Stop — 는 그 턴만 멈춘다), 그 플래그는
    방의 플래그를 함께 본다(`agent_stop.LinkedStop`). 방의 플래그는 표면(■·Ctrl+C)과 main 상자(닫기)에 걸린다 — 방 전체의
    정지다. 이미 선 방의 플래그는 새로 여는 턴에 물려주지 않는다(새 플래그를 건다). 턴 하나만의 정지는 그 턴의 플래그를
    세우는 것이다 — 표면이 턴의 시작에 받아 건다(`PumpSurface.turn_began` — web 의 ``/api/turn/{id}/stop``). 멈춘 런의 정지
    회신이 받는 쪽을 깨우는가는 그 런의 플래그가 정한다("Stop everything" 이 세운 방의 플래그면 깨우지 않는다 —
    `AgentRegistry.quiet_stops`) — 그 정지 뒤에 열린 턴은 새 방의 플래그를 받으므로 그 조용함을 풀지 않는다.

    감사: 턴들의 기록이 서로 끼어 쌓이므로 열린 턴이 하나도 없을 때(방이 조용해질 때) 그동안 끝난 런들을 한 구간으로
    감사한다(`SessionAuditor.runs_ended`). 런을 연 턴이 없었으면(명령만) 감사 커서를 움직이지 않는다 — 직렬과 같다.

    예외: 표면이 삼키지 않은 턴의 예외(턴의 일·턴 닫기)는 main 상자를 닫아 다른 턴과 펌프를 끝내고, 턴이 모두 끝난 뒤
    펌프가 다시 던진다(처음 것). 펌프 자신의 예외(턴 열기의 실패·Ctrl+C)도 main 상자를 닫고 — 열다 만 턴은 닫는다 —
    돌던 턴이 모두 끝나기를 기다린 뒤 다시 던진다. 어느 쪽이든 남는 턴 스레드는 없다: 턴은 그 스레드와 펌프 가운데
    먼저 쥔 쪽 하나가 맡는다 — 스레드를 띄우다(``start()`` 가 기다리는 동안) Ctrl+C 를 맞으면 스레드가 이미 턴을 쥐었으면
    펌프가 그 스레드를 기다리고, 아니면 펌프가 턴을 닫고 그 스레드는 돌더라도 턴을 쥐지 못해 아무것도 하지 않고 끝난다."""

    def __init__(self, deps: PumpDeps, *, max_concurrent: int):
        super().__init__(deps)
        self.max_concurrent = max_concurrent
        self._turns = TurnRegistry(
            deps.main_input.post, MAIN, max_concurrent=max_concurrent
        )
        #: 재진입 — 턴을 닫는 구간(락 안)의 실패도 `_fail` 이 같은 락으로 적는다
        self._lock = threading.RLock()
        #: 턴 id → 그 턴의 정지 플래그 — 돌고 있는(스레드가 있는) 턴만
        self._stops: dict[str, threading.Event] = {}
        #: 턴을 맡은 스레드 — 펌프 스레드만 만진다(`run` 이 모두 기다린다)
        self._threads: list[threading.Thread] = []
        #: 방이 마지막으로 조용했던 뒤 끝난 런들의 결과 — 다음 조용함이 감사한다
        self._ended: list = []
        self._failure: BaseException | None = None

    def route(self, text: str, item: dict | None, origin_turn: str) -> bool:
        """턴 경계에 흡수한 명령의 라우팅 — 그 턴의 정지 플래그와 턴으로."""
        with self._lock:
            stop = self._stops.get(origin_turn, self._stop)
        return self.deps.surface.route(
            text, item=item, stop=stop, origin_turn=origin_turn
        )

    def run(self) -> None:
        """턴을 여는 루프를 돈다. 어떻게 끝나든 돌던 턴이 모두 끝나기를 기다린다 — 펌프 자신의 예외는 main 상자를
        닫아(방의 정지) 턴들을 끝낸 뒤 다시 던지고, 턴의 예외는 그 뒤에 다시 던진다."""
        try:
            run_actor(self)
        except BaseException:
            self.deps.main_input.close()
            raise
        finally:
            for thread in self._threads:
                thread.join()
        if self._failure is not None:
            raise self._failure

    # ── `actor.Actor` ───────────────────────────────

    def should_stop(self) -> bool:
        with self._lock:
            if self._stops:
                return False  # 돌고 있는 턴이 있다 — 일이다
        return self.deps.policy.should_stop()

    def idle(self) -> None:
        with self._lock:
            quiet = not self._stops
        if quiet:
            self.deps.surface.idle()

    def take(self, timeout: float | None):
        """다음 턴 — ``(Turn, 흡수 항목)``(`MainInput.wait_to_open_turn`), `CLOSED`, 또는 None(시한). 터미널을 읽는
        표면이면 시한의 반은 터미널이다(직렬과 같다)."""
        read = self.deps.read_terminal
        if read is not None and timeout is not None and read(timeout / 2) is not None:
            timeout = timeout / 2
        return self.deps.main_input.wait_to_open_turn(self._turns, timeout=timeout)

    def open(self, got):
        """턴 하나를 연다 — 바쁨을 알리고, 그 턴의 정지 플래그를 짓고, 그 턴의 스레드를 띄운다. 말풍선과 런은 그
        스레드가 낸다(펌프에는 런을 돌려주지 않는다 — 말풍선은 그 턴의 묶음 안에, `PumpSurface.turn_began`). 스레드가
        턴을 맡기 전에 실패하면 그 말풍선을 여기서 내고(받은 말이 화면에서 사라지지 않게 — 정지 칸을 지은 뒤의 실패만,
        그 앞의 실패는 말풍선 없이) 그 턴을 닫고 다시 던진다 — `run` 이 main 상자를 닫고 돌던 턴들을 기다린다. 그 말풍선마저
        실패해도 던지는 것은 시작의 실패 그대로다(`_echo_after_failure`).

        턴은 ``claim`` 을 먼저 쥔 쪽이 맡는다 — 스레드는 첫 일로 쥐고, 펌프는 실패했을 때만 쥔다. ``start()`` 가 기다리는
        동안 Ctrl+C 를 맞으면 스레드가 이미 돌 수 있다: 스레드가 쥐었으면 그 스레드가 턴을 닫으니 펌프는 그 스레드를
        기다릴 목록에 넣고, 펌프가 쥐었으면 펌프가 닫는다(스레드는 돌더라도 쥐지 못해 아무것도 하지 않는다)."""
        turn, opened = got
        d = self.deps
        claim = threading.Lock()
        owed_echo = None  # 스레드가 턴을 맡지 못하면 펌프가 낼 말풍선
        try:
            with self._lock:
                # 바쁨은 락 안 — 마지막 턴이 닫히며 알리는 한가함(`_turn_closed`)과 순서가 뒤집히지 않게
                d.surface.busy()
                if self._stop is None or self._stop.is_set():
                    self._bind_stop(threading.Event())
                stop = agent_stop.LinkedStop(self._stop, d.main_input.closed)
                self._stops[turn.id] = stop
            owed_echo = opened.get("message")
            thread = threading.Thread(
                target=self._turn,
                args=(turn, opened, stop, claim),
                name=f"main-{turn.id}",
                daemon=True,
            )
            thread.start()
            self._threads = [t for t in self._threads if t.is_alive()] + [thread]
        except BaseException as failure:
            if claim.acquire(blocking=False):
                try:
                    if owed_echo is not None:
                        self._echo_after_failure(owed_echo, failure)
                finally:
                    self._close_turn(turn.id)
            else:
                self._threads.append(thread)
            raise

    def _echo_after_failure(self, item: dict, failure: BaseException) -> None:
        """시작에 실패한 턴의 말풍선(`open`) — 그 뒤 ``open`` 이 시작의 실패를 그대로 다시 던진다(그 원인·문맥은 손대지
        않는다). 말풍선마저 실패하면 그 실패는 시작의 실패를 가리지도, 그 원인인 척하지도 않는다: 표면의 오류 길
        (`run_failed` — web 은 화면에 알리고 받는다)로 따로 알리고, 표면이 받지 않으면(``Exception`` 이 아니거나, 알리다
        ``run_failed`` 자신이 실패해도) 시작의 실패의 문맥(``__context__``)으로 단다 — 그 자리가 비었을 때만(시작의 실패
        자신의 사슬이 먼저다)."""
        try:
            self.deps.surface.echo(item)
        except BaseException as echo_failure:
            taken = False
            if isinstance(echo_failure, Exception):
                # 알릴 길(렌더러)이 바로 망가진 것일 수 있다 — 알리다 실패하면 받지 않은 것으로 친다
                try:
                    taken = self.deps.surface.run_failed(echo_failure)
                except Exception:
                    taken = False
            if taken:
                return
            if failure.__context__ is None:
                # 말풍선의 실패가 자동으로 단 시작의 실패(처리 중이던 것)를 떼고 단다 — 둘이 서로를 가리키지 않게
                echo_failure.__context__ = None
                failure.__context__ = echo_failure

    # ── 턴 하나 (그 턴의 스레드) ─────────────────────

    def _turn(
        self, turn: Turn, opened: dict, stop: threading.Event, claim: threading.Lock
    ) -> None:
        """턴 하나의 일 — 그 턴의 스레드. 표면의 턴 묶음(`PumpSurface.turn_began`·`turn_ended`) 안에서 말풍선을 내고,
        명령이면 라우팅하고 아니면 런을 돌려 끝 정리를 한다. 어떻게 끝나든 턴을 닫는다."""
        if not claim.acquire(blocking=False):
            return  # 펌프가 먼저 쥐고 이 턴을 닫았다 — 띄우다 끊긴 스레드(`open`)
        d = self.deps
        ctx = getattr(d.main, "ctx", None)
        turn_id = turn.id
        try:
            with origin_turn_scope(ctx, turn_id):
                d.surface.turn_began(turn, opened, stop)
                try:
                    item = opened.get("message")
                    if item is not None:
                        d.surface.echo(item)
                    start = d.main.start(opened, stop, turn_id)
                    if turn.owner != SYSTEM:
                        start.turn_person = d.surface.person_name(turn.owner)
                    if item is not None and item.get("command"):
                        try:
                            routed = d.surface.route(
                                start.query, item=item, stop=stop, origin_turn=turn_id
                            )
                        except Exception as exc:
                            if not d.surface.run_failed(exc):
                                raise
                            return
                        if routed:
                            return
                    run_from = _next_ordinal(d.main)
                    end = self._run(start)
                    if end.outcome == "session_end":
                        return
                    self._settle(
                        end,
                        records=ctx.records_since(run_from) if ctx is not None else [],
                        origin_turn=turn_id,
                        stop=stop,
                        audit=self._ended.append,
                    )
                finally:
                    d.surface.turn_ended(turn)
        except BaseException as exc:
            self._fail(exc)
        finally:
            self._close_turn(turn_id)

    def _fail(self, exc: BaseException) -> None:
        """턴의 실패 — 처음 것을 적고 main 상자를 닫는다(다른 턴과 펌프를 끝낸다 — `run` 이 다시 던진다)."""
        with self._lock:
            if self._failure is None:
                self._failure = exc
        self.deps.main_input.close()

    def _close_turn(self, turn_id: str) -> None:
        """턴을 닫는다 — 창구의 턴(`MainInput.close_turn` — 턴 수가 바뀌었다고 알린다), 그 턴의 체크인 기억
        (`AgentRegistry.drop_mailbox` — 그 턴 id 로 기다릴 런은 더 없다), 이 액터의 정지 칸, 이 순서로(한쪽이 던져도
        나머지는 한다). 창구가 먼저다 — 방이 한가해질 때(`_turn_closed`) 창구에 열린 턴이 남아 있지 않다. 그 예외는
        턴의 실패다."""
        try:
            try:
                self.deps.main_input.close_turn(self._turns, turn_id)
            finally:
                try:
                    self.deps.agent_registry.drop_mailbox(turn_id)
                finally:
                    self._turn_closed(turn_id)
        except BaseException as exc:
            self._fail(exc)

    def _turn_closed(self, turn_id: str) -> None:
        """턴이 닫혔다 — 마지막 턴이면 방이 조용하다: 방의 정지 플래그를 풀고, 그동안 끝난 런들을 감사하고(예외는 끝
        정리와 같이 `run_failed`), 표면에 한가함을 알린다. 모두 락 안이다 — 펌프가 다음 턴을 열어 그 기록이 감사 구간에
        섞이거나 그 턴의 바쁨이 이 한가함보다 먼저 가지 않게. 정지 칸을 짓기 전에 실패한 턴도 온다(칸이 없다)."""
        d = self.deps
        with self._lock:
            self._stops.pop(turn_id, None)
            if self._stops:
                return
            self._bind_stop(None)
            ended, self._ended = self._ended, []
            if ended and d.auditor is not None:
                try:
                    d.auditor.runs_ended(ended)
                except Exception as exc:
                    if not d.surface.run_failed(exc):
                        self._fail(exc)
            d.surface.idle()


def _no_audit(result) -> None:
    """감사자가 없는 세션의 감사 자리."""


def _next_ordinal(main) -> int:
    """main 컨텍스트에 다음으로 붙을 레코드의 서수 — 런이 기록한 것을 가르는 기준(컨텍스트가 없으면 0)."""
    ctx = getattr(main, "ctx", None)
    return ctx.next_ordinal if ctx is not None else 0
